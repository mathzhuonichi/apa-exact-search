"""Check independent maxima concurrently, retaining only certified NO coverage.

Uses a separate output/checkpoint; never edits a historical campaign's state.
By default, divide all logical CPUs among up to six simultaneous maxima.
"""

import argparse
from bisect import bisect_right
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import contextmanager
import gzip
import json
import math
import os
from pathlib import Path
import subprocess
import threading
import time

from run_events_campaign import campaign_options, run_one, save


def worker_layout(logical_processors, jobs=0, threads=0):
    if not jobs:
        jobs = max(n for n in range(1, min(6, logical_processors) + 1)
                   if logical_processors % n == 0)
    return jobs, threads or max(1, logical_processors // jobs)


class Processes:
    """Own every solver/checker subprocess so interruption leaves no workers."""

    def __init__(self):
        self.lock = threading.Lock()
        self.active = set()
        self.stopped = False

    def run(self, command, *, timeout=None, check=False, **kwargs):
        with self.lock:
            if self.stopped:
                raise InterruptedError('parallel run stopped')
            if os.name == 'nt':
                kwargs['creationflags'] = subprocess.CREATE_NO_WINDOW
            process = subprocess.Popen(command, **kwargs)
            self.active.add(process)
        try:
            try:
                stdout, stderr = process.communicate(timeout=timeout)
            except subprocess.TimeoutExpired:
                process.kill()
                process.communicate()
                raise
            with self.lock:
                if self.stopped and process.returncode != 0:
                    raise InterruptedError('parallel run stopped')
            result = subprocess.CompletedProcess(command, process.returncode, stdout, stderr)
            if check:
                result.check_returncode()
            return result
        finally:
            with self.lock:
                self.active.discard(process)

    def stop(self):
        with self.lock:
            self.stopped = True
            for process in self.active:
                if process.poll() is None:
                    process.kill()


@contextmanager
def output_lock(output):
    """OS releases the lock after a crash; a leftover file never blocks resume."""
    with (output / '.runner.lock').open('a+b') as handle:
        if handle.tell() == 0:
            handle.write(b'0')
            handle.flush()
        handle.seek(0)
        try:
            if os.name == 'nt':
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            raise ValueError('another runner already owns this output directory') from error
        try:
            yield
        finally:
            handle.seek(0)
            if os.name == 'nt':
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(handle, fcntl.LOCK_UN)


def artifact(output, kind, maximum, suffix):
    lower = maximum // 1000 * 1000
    return output / kind / f'{lower}-{lower + 999}' / f'{maximum}{suffix}'


def check_one(binary, checker, output, maximum, timeout, options, processes):
    started = time.perf_counter()
    try:
        status, reason = run_one(binary, output / 'work', maximum, timeout, options,
                                 checker=checker, process_runner=processes.run)
        folder = output / 'work' / 'candidates' / str(maximum)
        if status == 'NO':
            # Both the report and separate replay were already accepted by run_one.
            proof = artifact(output, 'proofs', maximum, '.proof.json.gz')
            proof.parent.mkdir(parents=True, exist_ok=True)
            temporary = proof.with_suffix(proof.suffix + '.tmp')
            temporary.write_bytes(gzip.compress((folder / 'proof.json').read_bytes(), compresslevel=1))
            os.replace(temporary, proof)
            report = json.loads((folder / 'result.json').read_text(encoding='utf-8'))
            report['parallel_audit'] = {
                'proof_replay': 'VERIFIED_NO', 'checker': str(checker),
                'proof_file': str(proof.relative_to(output)),
            }
            record = artifact(output, 'records', maximum, '.json')
            record.parent.mkdir(parents=True, exist_ok=True)
            save(record, report)
            # Compact successful attempts to one result and one compressed proof.
            # Failed/interrupted diagnostics and older archived attempts stay intact.
            for name in ('proof.json', 'result.json', 'stdout.log', 'stderr.log',
                         'verify.log', 'verify-stderr.log'):
                (folder / name).unlink(missing_ok=True)
            if not any(folder.iterdir()):
                folder.rmdir()
        return {'maximum': maximum, 'status': status, 'reason': reason,
                'wall_seconds': time.perf_counter() - started}
    except InterruptedError:
        return {'maximum': maximum, 'status': 'INTERRUPTED',
                'reason': 'parallel run stopped; no completed result accepted'}
    except Exception as error:
        return {'maximum': maximum, 'status': 'ERROR', 'reason': str(error)}


def advance(sequence, state, completed):
    """Only a gap-free prefix of separately certified NOs moves the boundary."""
    pending = set(state['pending_verified_no'])
    for result in completed:
        if result['status'] == 'NO':
            pending.add(result['maximum'])
    cursor = bisect_right(sequence, state['last_verified_no'])
    while cursor < len(sequence) and sequence[cursor] in pending:
        state['last_verified_no'] = sequence[cursor]
        pending.remove(sequence[cursor])
        cursor += 1
    state['verified_no_count'] = cursor
    state['pending_verified_no'] = sorted(pending)
    state['completed_no_count'] = cursor + len(pending)


def replay_pending(sequence, state, output, checker, processes):
    boundary = state['last_verified_no']
    cursor = bisect_right(sequence, boundary)
    if (boundary != state['selection']['start_at'] - 1
            and (cursor == 0 or sequence[cursor - 1] != boundary)):
        raise ValueError('checkpoint boundary is outside the selected sequence')
    if state['verified_no_count'] != cursor:
        raise ValueError('checkpoint count disagrees with its boundary')
    pending = state['pending_verified_no']
    if pending != sorted(set(pending)) or any(n <= boundary or n not in sequence for n in pending):
        raise ValueError('invalid pending maxima in checkpoint')
    scratch = output / 'replay'
    scratch.mkdir(exist_ok=True)
    for maximum in pending:
        proof = artifact(output, 'proofs', maximum, '.proof.json.gz')
        payload = gzip.decompress(proof.read_bytes())
        certificate = json.loads(payload)
        if not isinstance(certificate, dict) or certificate.get('maximum') != maximum:
            raise ValueError(f'pending proof identifies a different maximum: {maximum}')
        path = scratch / f'{maximum}.json'
        path.write_bytes(payload)
        try:
            result = processes.run([str(checker), 'verify-events', '--proof', str(path)],
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                   timeout=60, check=False)
            if result.returncode or result.stdout.strip() != 'VERIFIED_NO':
                raise ValueError(f'pending proof replay failed: {maximum}')
        finally:
            path.unlink(missing_ok=True)


def execute(sequence, state, output, jobs, worker, processes):
    """One coordinator writes checkpoints; workers own distinct maximum folders."""
    advance(sequence, state, [])
    boundary = state['last_verified_no']
    pending = set(state['pending_verified_no'])
    remaining = iter(n for n in sequence if n > boundary and n not in pending)
    running = {}
    failures = []
    interrupted = False
    pool = ThreadPoolExecutor(max_workers=jobs)
    state.update(state='RUNNING', attention=None, unresolved=[])
    save(output / 'state.json', state)

    def fill():
        while len(running) < jobs:
            maximum = next(remaining, None)
            if maximum is None:
                break
            running[pool.submit(worker, maximum)] = maximum

    try:
        fill()
        while running:
            try:
                done, _ = wait(running, return_when=FIRST_COMPLETED)
            except KeyboardInterrupt:
                interrupted = True
                processes.stop()
                continue
            completed = []
            for future in done:
                maximum = running.pop(future)
                try:
                    result = future.result()
                except Exception as error:
                    result = {'maximum': maximum, 'status': 'ERROR', 'reason': str(error)}
                if result.get('maximum') != maximum:
                    result = {'maximum': maximum, 'status': 'ERROR', 'reason': 'worker maximum mismatch'}
                completed.append(result)
                print(json.dumps(result), flush=True)
            failures.extend(result for result in completed if result['status'] != 'NO')
            if failures:
                processes.stop()
            advance(sequence, state, completed)
            state['unresolved'] = sorted(failures, key=lambda r: r['maximum'])
            state['attention'] = min(failures, key=lambda r: r['maximum']) if failures else None
            if failures or interrupted:
                state['state'] = 'PAUSED' if interrupted else 'ATTENTION'
            save(output / 'state.json', state)
            if not failures and not interrupted:
                fill()
    except BaseException:
        processes.stop()
        state['state'] = 'PAUSED'
        save(output / 'state.json', state)
        raise
    finally:
        pool.shutdown(wait=True, cancel_futures=True)
    if interrupted:
        state['state'] = 'PAUSED'
    elif failures:
        state['state'] = 'ATTENTION'
    else:
        state['state'] = 'COMPLETE'
    save(output / 'state.json', state)
    return 0 if state['state'] == 'COMPLETE' else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--binary', type=Path, required=True)
    parser.add_argument('--checker', type=Path, help='defaults to the solver binary; can use the baseline checker')
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--start-at', type=int, required=True)
    parser.add_argument('--through', type=int, default=1_000_000)
    parser.add_argument('--candidates', type=Path, help='optional sorted residual list; otherwise check every integer')
    parser.add_argument('--jobs', type=int, default=0, help='simultaneous maxima; 0 selects up to six')
    parser.add_argument('--threads', type=int, default=0, help='solver threads per maximum; 0 divides logical CPUs among jobs')
    parser.add_argument('--candidate-timeout-seconds', type=float, default=600)
    args = parser.parse_args()
    if not 1 <= args.start_at <= args.through <= 1_000_000:
        parser.error('require 1 <= start-at <= through <= 1000000')
    if args.jobs < 0 or args.threads < 0:
        parser.error('jobs and threads must be non-negative')
    if not math.isfinite(args.candidate_timeout_seconds) or args.candidate_timeout_seconds <= 0:
        parser.error('candidate-timeout-seconds must be finite and positive')
    cpu = os.cpu_count() or 1
    jobs, threads = worker_layout(cpu, args.jobs, args.threads)
    binary = args.binary.resolve()
    checker = (args.checker or args.binary).resolve()
    if not binary.is_file() or not checker.is_file():
        parser.error('solver and checker executables must exist')
    selection = {'kind': 'residual_list' if args.candidates else 'every_integer',
                 'start_at': args.start_at, 'through': args.through}
    if args.candidates:
        sequence = list(map(int, args.candidates.read_text(encoding='utf-8').split()))
        if sequence != sorted(set(sequence)) or any(n < 1 or n > 1_000_000 for n in sequence):
            parser.error('candidates must be sorted, distinct maxima in [1, 1000000]')
        sequence = [n for n in sequence if args.start_at <= n <= args.through]
    else:
        sequence = range(args.start_at, args.through + 1)
    if not sequence:
        parser.error('selected sequence is empty')
    output = args.output.resolve()
    output.mkdir(parents=True, exist_ok=True)
    options = campaign_options(threads=threads)
    execution = {'jobs': jobs, 'threads_per_job': threads, 'logical_processors': cpu,
                 'requested_compute_threads': jobs * threads,
                 'binary': str(binary), 'checker': str(checker),
                 'candidate_timeout_seconds': args.candidate_timeout_seconds}
    processes = Processes()
    try:
        with output_lock(output):
            state_path = output / 'state.json'
            if state_path.exists():
                state = json.loads(state_path.read_text(encoding='utf-8'))
                if state.get('format') != 'parallel-events-v1' or state.get('selection') != selection:
                    parser.error('output belongs to another runner or selection; use a new output directory')
                if args.candidates and json.loads((output / 'sequence.json').read_text()) != sequence:
                    parser.error('candidate sequence differs from the saved sequence')
                if state.get('execution') != execution:
                    state.setdefault('execution_changes', []).append({
                        'after_verified_no': state['last_verified_no'],
                        'previous': state['execution'], 'new': execution,
                    })
                replay_pending(sequence, state, output, checker, processes)
            else:
                if args.candidates:
                    save(output / 'sequence.json', sequence)
                state = {'format': 'parallel-events-v1', 'selection': selection,
                         'last_verified_no': args.start_at - 1,
                         'verified_no_count': 0, 'completed_no_count': 0,
                         'pending_verified_no': [], 'state': 'RUNNING', 'attention': None}
            state.update(execution=execution, solver_options=options)
            print(json.dumps({'execution': execution, 'selection': selection}), flush=True)
            return execute(sequence, state, output, jobs,
                           lambda n: check_one(binary, checker, output, n,
                                               args.candidate_timeout_seconds, options, processes),
                           processes)
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        parser.error(str(error))
    except KeyboardInterrupt:
        processes.stop()
        return 130


if __name__ == '__main__':
    raise SystemExit(main())
