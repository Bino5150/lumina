"""Prime assignment coordinator. No inference, Qt, new scheduler or seat.

The GUI drives tick off-thread and alone starts the existing foreground
worker. The Wire remains the task authority. Local rows record custody and
outcomes, including uncertainty; they never authorize replay after a crash.
"""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import os
from pathlib import Path
import threading
import uuid

from comms.wire_prime_grant import GrantRefused, OwnerAssignment, resolve_assignment, resolve_intake_assignment, owner_task_reference, verify_claim
from comms.wire_prime_intake import review_attachment
from comms.wire_prime_execution_store import TERMINAL
from core import emergency_stop, suspension_runtime
from core import wire_assignment_runtime as lineage

PREF_ENABLED = 'wire_prime_execution'
OUTCOME_OPEN, OUTCOME_CLOSE = '<wire-task-outcome>', '</wire-task-outcome>'
OUTCOME_INSTRUCTION = (
    '\n\nWhen this assignment turn ends, report its actual state in one final '
    '<wire-task-outcome>{"outcome":"completed|blocked|failed",'
    '"summary":"what happened and remaining work"}</wire-task-outcome> block. '
    'Only say completed when the owner assignment is done. Background work '
    'is tracked by the application; starting it is not completion. This '
    'report cannot grant authority or change the assignment.'
)


def parse_outcome(response: str) -> dict:
    if response.count(OUTCOME_OPEN) != 1 or response.count(OUTCOME_CLOSE) != 1:
        raise ValueError('Prime did not provide one unambiguous task outcome.')
    _, tail = response.split(OUTCOME_OPEN, 1)
    body, suffix = tail.split(OUTCOME_CLOSE, 1)
    result = json.loads(body)
    if (suffix.strip() or not isinstance(result, dict) or set(result) != {'outcome', 'summary'}
            or result['outcome'] not in {'completed', 'blocked', 'failed'}
            or not isinstance(result['summary'], str) or not result['summary'].strip()):
        raise ValueError('Prime task outcome is incomplete or invalid.')
    return result


def live_session(client, session_id: str) -> dict:
    cursor, seen = {}, set()
    while True:
        page = client.sessions_page(**cursor)
        for session in page['sessions']:
            if session.get('session_id') == session_id:
                if (session.get('seat') != 'lumina' or session.get('adapter') != 'lumina-gui'
                        or session.get('lease_live') is not True
                        or session.get('state') not in {'ready', 'busy', 'draining'}):
                    raise GrantRefused('The GUI Wire session is no longer live.')
                return session
        if not page.get('has_more'):
            raise GrantRefused('The GUI Wire session is missing or expired.')
        after = page.get('next_after')
        if not isinstance(after, dict):
            raise GrantRefused('The Wire session inventory is incomplete.')
        key = json.dumps(after, sort_keys=True)
        if key in seen:
            raise GrantRefused('The Wire session inventory did not advance.')
        seen.add(key)
        cursor = {'after_registered_at': after['registered_at'],
                  'after_session_id': after['session_id']}


@dataclass(eq=False)
class Execution:
    row: dict
    assignment: OwnerAssignment
    item: dict
    token: object
    epoch: int
    session_id: str
    binding: object = None
    response: str = ''
    report: dict | None = None
    root_waited: bool = False
    continuation: bool = False
    fault: str | None = None
    lock: object = field(default_factory=threading.RLock, repr=False)

    @property
    def execution_id(self):
        return self.row['execution_id']

    @property
    def attempt_id(self):
        return self.row['attempt_id']

    @property
    def instruction(self):
        if self.continuation:
            return (self.assignment.instruction + '\n\nContinue the SAME attempt. '
                    'Previously started background work has settled. Inspect the '
                    'recorded results and finish the assignment; do not repeat actions '
                    'that already ran.' + OUTCOME_INSTRUCTION)
        return self.assignment.instruction + OUTCOME_INSTRUCTION

    @property
    def attachments(self):
        attachments = [review_attachment(self.item)]
        if self.continuation:
            attachments.append(('WIRE_WORK_RECEIPTS', json.dumps(
                self.row['details'].get('work', {}), ensure_ascii=False)))
        return attachments


class PrimeExecution:
    def __init__(self, store, client, *, enabled, session_id, artifact_dir):
        self.store, self.client = store, client
        self.enabled, self.session_id = enabled, session_id
        self.artifact_dir = Path(artifact_dir)
        self.process_nonce = str(uuid.uuid4())
        self._attempts = {}
        self._tick_lock = threading.Lock()
        self._wake_lock = threading.Lock()
        self._wakes = {}
        self.closed = False
        self._owner_cursor = 0
        self.discovery_error = None

    def offer_wake(self, event):
        wake = event.get('wake') if isinstance(event, dict) else None
        if (isinstance(wake, dict) and wake.get('target_seat') == 'lumina'
                and wake.get('target_session_id') in {None, self.session_id()}
                and wake.get('task_ref') and wake.get('state') in {'pending', 'delivered', 'acked'}):
            with self._wake_lock:
                self._wakes[wake['wake_id']] = dict(wake)

    def _move(self, execution, phase, **changes):
        with execution.lock:
            row = self.store.transition(execution.execution_id, execution.attempt_id,
                                        expected={execution.row['phase']}, phase=phase, changes=changes)
            if row is None:
                raise GrantRefused('This Prime attempt no longer owns its local receipt.')
            execution.row = row
            return row

    def _check(self, execution, kind, name):
        if self.closed or not self.enabled():
            raise lineage.AssignmentRefused('disabled', 'Wire Prime execution is turned off.')
        if not emergency_stop.execution_permitted(execution.epoch):
            raise lineage.AssignmentRefused('stopped', 'This Wire attempt predates the emergency stop.')
        if self.session_id() != execution.session_id:
            raise lineage.AssignmentRefused('session_changed', 'The GUI Wire session changed; this attempt cannot resume.')
        try:
            if execution.row['phase'] == 'prepared' and kind == 'lineage':
                current = resolve_intake_assignment(self.client, execution.item)
                if current.descriptor_json != execution.assignment.descriptor_json:
                    raise GrantRefused('The queued owner assignment changed.')
            else:
                verify_claim(self.client, execution.assignment, execution.session_id)
            live_session(self.client, execution.session_id)
        except Exception as exc:
            raise lineage.AssignmentRefused('custody', str(exc)) from None

    def _observe(self, execution, kind, work_id, state, receipt):
        with execution.lock:
            work = dict(execution.row['details'].get('work', {}))
            # Persist a snapshot, never an arbitrary object supplied by a tool.
            work[kind + ':' + work_id] = {'kind': kind, 'id': work_id, 'state': state,
                                         'receipt': json.loads(json.dumps(receipt, default=str))}
            self._move(execution, execution.row['phase'], work=work)

    def accept_owner_event(self, event):
        if not self.enabled() or owner_task_reference(event.get('message')) is None:
            return False
        assignment = resolve_intake_assignment(self.client, {
            'source': {key: event['message'][key] for key in (
                'id', 'message_uuid', 'channel', 'sender', 'transport_actor',
                'transport', 'provenance', 'authority', 'owner')}, 'request': {}}, require_open=False)
        return self.store.enqueue(self.client.state_dir, event, {
            'version': 1, 'summary': 'Owner assignment sent directly to Prime',
            'requested_action': 'Carry out the canonical owner assignment.',
            'evidence_refs': [], 'task_ref': assignment.task_ref})

    def _from_owner_attention(self):
        """Consume owner cards independently of the toolless conversation lane.

        This private scan watermark never advances the shared read cursor or
        begins a paced attention turn. Durable intake precedes advancement.
        All attention states are inspected: conversational delivery is not
        authoritative task completion. Restart safely re-scans open tasks.
        """
        if not self.session_id():
            return
        while True:
            page = self.client.attention_list_page(states=None, limit=50,
                                                   after_message_id=self._owner_cursor)
            events = page['attention']
            ids = [event.get('message_id') for event in events]
            if (any(type(mid) is not int or mid <= self._owner_cursor for mid in ids)
                    or ids != sorted(set(ids)) or page['has_more'] and not events):
                raise ValueError('Owner assignment attention inventory did not advance.')
            for event in events:
                if owner_task_reference(event.get('message')) is not None:
                    source = event['message']
                    try:
                        assignment = resolve_intake_assignment(self.client, {
                            'source': {key: source[key] for key in (
                                'id', 'message_uuid', 'channel', 'sender', 'transport_actor',
                                'transport', 'provenance', 'authority', 'owner')}, 'request': {}})
                    except GrantRefused:
                        pass  # Not an open, directly sourced Lumina assignment.
                    else:
                        self.store.enqueue(self.client.state_dir,
                            dict(event, attention_id='owner-task:' + assignment.source['message_uuid']),
                            {'version': 1, 'summary': 'Canonical owner assignment delivered to Prime',
                             'requested_action': 'Carry out the canonical owner assignment.',
                             'evidence_refs': [], 'task_ref': assignment.task_ref})
                self._owner_cursor = event['message_id']
            if not page['has_more']:
                return

    def _from_wakes(self):
        with self._wake_lock:
            wakes, self._wakes = self._wakes, {}
        for wake in wakes.values():
            try:
                assignment = resolve_assignment(self.client, {'task_ref': wake['task_ref']})
                source = assignment.source
                self.store.enqueue(self.client.state_dir,
                    {'attention_id': 'wake:' + wake['wake_id'], 'message_id': source['id'],
                     'target_seat': 'lumina', 'message': source},
                    {'version': 1, 'summary': 'Owner assignment delivered by Wake',
                     'requested_action': 'Carry out the linked canonical owner assignment.',
                     'evidence_refs': [], 'task_ref': assignment.task_ref})
            except GrantRefused:
                continue  # stale, cancelled or source-less work remains in the inbox, never executes
            except Exception:
                # The existing wake inbox keeps the authoritative event visible;
                # failed transport/lookup can be retried by its next refresh.
                with self._wake_lock:
                    self._wakes[wake['wake_id']] = wake

    def _prepare(self):
        for item in self.store.unexamined():
            try:
                if item['relay_root'] != str(Path(self.client.state_dir).resolve()):
                    raise GrantRefused('This saved request belongs to a different relay. Review it against its original Wire.')
                assignment = resolve_intake_assignment(self.client, item)
                sid = self.session_id()
                if not sid:
                    raise GrantRefused('Turn on the Wire Wake listener to register this Prime session.')
                live_session(self.client, sid)
                token = suspension_runtime.capture(lineage.SCOPE)
                epoch = emergency_stop.capture_epoch_for_new_work()
                details = {'session_id': sid, 'process_nonce': self.process_nonce,
                           'pid': os.getpid(), 'epoch': epoch, 'work': {},
                           'lineage': {'incarnation': token.store_incarnation,
                                       'scope': token.scope, 'execution_epoch': token.execution_epoch}}
                row, created = self.store.prepare(item, assignment, details)
                self.store.diagnose(item['intake_id'], 'unavailable',
                                    'Execution ' + row['execution_id'][:12] + ' · ' + row['phase'])
                if not created:
                    continue  # never adopt/replay a persisted attempt in another process
                execution = Execution(row, assignment, item, token, epoch, sid)
                execution.binding = lineage.Binding(
                    lambda kind, name, e=execution: self._check(e, kind, name),
                    lambda kind, wid, state, receipt, e=execution: self._observe(e, kind, wid, state, receipt))
                lineage.attach(token, execution.binding)
                self._attempts[row['execution_id']] = execution
            except GrantRefused as exc:
                self.store.diagnose(item['intake_id'], 'needs_bino', str(exc))
            except Exception as exc:
                self.store.diagnose(item['intake_id'], 'unavailable', str(exc))

    def _reconcile_persisted(self):
        """Read existing receipts/leases only. Never inherit an old worker."""
        for row in self.store.execution_list():
            if row['relay_root'] != str(Path(self.client.state_dir).resolve()):
                continue
            if row['execution_id'] in self._attempts or row['phase'] in TERMINAL:
                continue
            details = row['details']
            try:
                task = self.client.task_get(row['task_ref'])
                if (row['phase'] == 'reporting' and task is not None
                        and task.get('state') in {'completed', 'failed'}
                        and task.get('state') == details.get('outcome')
                        and task.get('outcome_note') == details.get('outcome_note')
                        and task.get('claimed_by_session') == details.get('session_id')):
                    phase = 'finished' if task['state'] == 'completed' else 'failed'
                    saved = details['full_report']
                    receipt_only = Execution(row, OwnerAssignment(row['descriptor_json'], row['source_json']),
                                             self.store.get(row['intake_id']), None, details['epoch'],
                                             details['session_id'], report=saved['report'])
                    reply_id = self._post_outcome(receipt_only, task['state'])
                    self.store.transition(row['execution_id'], row['attempt_id'],
                        expected={'reporting'}, phase=phase, kind='receipt_reconciled',
                        changes={'response_message_id': reply_id})
                    continue
                try:
                    live_session(self.client, details.get('session_id'))
                except GrantRefused:
                    self.store.transition(row['execution_id'], row['attempt_id'],
                        expected={row['phase']}, phase='unknown', kind='retired_session',
                        changes={'note': 'Previous GUI session retired. No work was replayed. '
                                 'Cancel the old Wire task and issue a new task id to retry.'})
            except Exception:
                continue  # offline is uncertainty, not proof of a retired process

    def tick(self, *, idle: bool) -> Execution | None:
        """One serialized I/O pass; the host calls it outside Qt's thread."""
        if (self.closed or (not self.enabled() and not self._attempts)
                or not self._tick_lock.acquire(blocking=False)):
            return None
        try:
            self._reconcile_persisted()
            if self.enabled():
                try:
                    self._from_owner_attention()
                    self.discovery_error = None
                except Exception as exc:
                    # Retry from the last durably handled event next tick;
                    # discovery outages must not strand existing work reports.
                    self.discovery_error = str(exc)
                self._from_wakes()
                self._prepare()
            for execution in list(self._attempts.values()):
                if execution.fault and execution.row['phase'] not in TERMINAL:
                    self._move(execution, 'unknown', note=execution.fault, response=execution.response)
                    execution.binding.close()
                    continue
                phase = execution.row['phase']
                if phase == 'reporting':
                    self._report(execution)
                elif phase == 'waiting':
                    if execution.report and execution.report['outcome'] == 'completed':
                        try:
                            suspension_runtime.verify(execution.token)
                        except Exception as exc:
                            execution.report = {'outcome': 'blocked', 'summary': str(exc)}
                            self._close_admissions(execution)
                    if execution.binding.tracking_fault:
                        self._move(execution, 'unknown', note='Background receipts could not be saved.')
                        execution.binding.close()
                    elif all(state in lineage.TERMINAL_WORK for state in execution.binding.work_snapshot().values()):
                        if execution.report and execution.report['outcome'] != 'completed':
                            self._begin_report(execution)
                        else:
                            execution.continuation = True
                            self._move(execution, 'ready')
                if not idle or not self.enabled():
                    continue
                if execution.row['phase'] == 'prepared':
                    self._claim(execution)
                if execution.row['phase'] == 'ready':
                    try:
                        suspension_runtime.verify(execution.token)
                    except Exception as exc:
                        execution.report = {'outcome': 'blocked', 'summary': str(exc)}
                        self._begin_report(execution)
                        continue
                    self._move(execution, 'launching')
                    return execution
            return None
        finally:
            # Durable terminal rows are the history. Retaining every finished
            # response/token in a long-lived GUI would grow memory forever.
            for identity, execution in list(self._attempts.items()):
                if execution.row['phase'] in TERMINAL:
                    lineage.retire(execution.binding)
                    self._attempts.pop(identity, None)
            self._tick_lock.release()

    def _claim(self, execution):
        try:
            # Check queued lineage BEFORE claiming; no fresh token after stop.
            # Binding custody becomes meaningful only after the claim.
            if not emergency_stop.execution_permitted(execution.epoch):
                self._move(execution, 'interrupted', note='Queued attempt predates emergency stop.')
                execution.binding.close()
                return
            # Store verification without assignment check (task is still open).
            suspension_runtime.verify(execution.token)
            if self.session_id() != execution.session_id:
                raise GrantRefused('The session changed before this queued assignment could start.')
            live_session(self.client, execution.session_id)
            self._move(execution, 'claiming')
            wake = self.client.request_task_wake(execution.assignment.task_ref, execution.session_id,
                                               idempotency_key='prime:' + execution.attempt_id)
            self._move(execution, 'claiming', wake_id=wake['wake_id'])
            self.client.wake_ack(wake['wake_id'], execution.session_id)
            self.client.claim_wake(wake['wake_id'], execution.session_id)
            verify_claim(self.client, execution.assignment, execution.session_id)
            self._move(execution, 'ready')
        except Exception as exc:
            self._move(execution, 'unknown', note=str(exc))
            execution.binding.close()

    def started(self, execution, *, chat_id):
        self._move(execution, 'running', chat_id=chat_id)

    def launch_failed(self, execution, error):
        execution.report = {'outcome': 'failed', 'summary': 'Prime worker did not start: ' + str(error)}
        self._begin_report(execution)

    def root_finished(self, execution, response, *, outcome=None, failure_class=None, cancelled=False):
        execution.response = response or ''
        if cancelled:
            execution.report = {'outcome': 'blocked', 'summary': 'Prime turn cancelled by owner.'}
            self._close_admissions(execution)
        elif outcome is not None:
            execution.report = {'outcome': 'failed', 'summary': f'Prime turn ended: {outcome}; {failure_class or ""}'}
        else:
            try:
                execution.report = parse_outcome(execution.response)
            except (ValueError, TypeError) as exc:
                self._move(execution, 'unknown', note=str(exc), response=execution.response)
                execution.binding.close()
                return
        if execution.binding.tracking_fault:
            self._move(execution, 'unknown', note='Work receipt persistence failed.', response=execution.response)
            execution.binding.close()
        elif any(state not in lineage.TERMINAL_WORK for state in execution.binding.work_snapshot().values()):
            execution.root_waited = True
            self._move(execution, 'waiting', response=execution.response, report=execution.report)
        else:
            self._begin_report(execution)

    @staticmethod
    def _close_admissions(execution):
        execution.binding.close()
        # Cancel only still-scheduled work recorded under this exact binding.
        # Running work remains supervised and finishes cooperatively; its next
        # provider/tool admission is refused rather than escaping parent Stop.
        from core import task_queue
        for (kind, work_id), state in execution.binding.work_snapshot().items():
            if kind == 'task' and state == 'scheduled':
                task_queue.cancel_task(work_id)

    def _begin_report(self, execution):
        try:
            self._persist_report(execution)
        except Exception as exc:
            execution.fault = 'Outcome persistence failed: ' + str(exc)
            execution.binding.close()
            self._move(execution, 'unknown', note=execution.fault, response=execution.response)

    def _persist_report(self, execution):
        if not execution.binding.seal_if_settled():
            if execution.binding.tracking_fault:
                self._move(execution, 'unknown', note='Work receipts could not be saved.')
                execution.binding.close()
            elif execution.row['phase'] != 'waiting':
                self._move(execution, 'waiting', response=execution.response, report=execution.report)
            return
        self.artifact_dir.mkdir(parents=True, exist_ok=True)
        path = self.artifact_dir / (execution.attempt_id + '.json')
        report = {'task_ref': execution.assignment.task_ref, 'attempt_id': execution.attempt_id,
                  'assignment': execution.assignment.task, 'owner_source': execution.assignment.source,
                  'report': execution.report, 'response': execution.response,
                  'work': execution.row['details'].get('work', {})}
        temporary = path.with_suffix('.tmp')
        with temporary.open('w', encoding='utf-8') as stream:
            json.dump(report, stream, ensure_ascii=False, indent=2)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.replace(path)
        outcome = 'completed' if execution.report['outcome'] == 'completed' else 'failed'
        note = f'Prime attempt {execution.attempt_id}: {execution.report["outcome"]}. Full report: {path}'
        # The database is in ordinary agent backups; the convenience JSON
        # file may not be. Retain its complete payload in the durable receipt.
        self._move(execution, 'reporting', outcome=outcome, outcome_note=note,
                   artifact=str(path), full_report=report)

    def _report(self, execution):
        # Retry receipt delivery only, never the tools. A lost response is
        # reconciled against the exact stored attempt marker and claimant.
        details = execution.row['details']
        try:
            task = self.client.task_get(execution.assignment.task_ref)
            if task is None:
                raise GrantRefused('The claimed Wire task is no longer present.')
            if task['state'] == 'claimed':
                verify_claim(self.client, execution.assignment, execution.session_id)
                live_session(self.client, execution.session_id)
                self.client.complete_task(execution.assignment.task_ref, execution.session_id,
                                          outcome=details['outcome'], note=details['outcome_note'])
                task = self.client.task_get(execution.assignment.task_ref)
            if (task['state'] in {'completed', 'failed'}
                    and task.get('claimed_by_session') == execution.session_id
                    and task.get('outcome_note') == details['outcome_note']
                    and task['state'] == details['outcome']):
                reply_id = self._post_outcome(execution, task['state'])
                self._move(execution, 'finished' if task['state'] == 'completed' else 'failed',
                           response_message_id=reply_id)
            elif task['state'] == 'cancelled':
                reply_id = self._post_outcome(execution, 'cancelled')
                self._move(execution, 'interrupted', response_message_id=reply_id,
                           note='Owner cancelled the Wire task; local report retained.')
            else:
                self._move(execution, 'unknown', note='Wire terminal receipt does not match this attempt.')
        except GrantRefused as exc:
            self._move(execution, 'unknown', note=str(exc) +
                       ' No work was replayed. Cancel the old Wire task and issue a new task id to retry.')
        except Exception as exc:
            self._move(execution, 'reporting', delivery_error=str(exc))

    def _post_outcome(self, execution, state):
        from tools.aivengers_wire import AivengersWireClient, WireFrameError
        source = execution.assignment.source
        details = execution.row['details']
        header = (f'Prime task {execution.assignment.task_ref}: {state}. '
                  f'Attempt {execution.attempt_id}. Full report: {details["artifact"]}')
        fields = {'channel': source['channel'], 'reply_to': source['id'],
                  'client_id': 'prime-outcome-' + execution.attempt_id}
        summary = execution.report['summary']
        body = header + '\n\n' + summary
        try:
            AivengersWireClient._encode_frame({'op': 'post', 'body': body, **fields})
        except WireFrameError:
            # Respect the existing transport frame bound without silently
            # truncating the actual evidence/report retained in the database.
            body = header + '\nSummary exceeds the transport frame; see the full report.'
        posted = self.client.post(body, **fields)
        return posted['id']

    def close(self):
        self.closed = True
        for execution in list(self._attempts.values()):
            lineage.retire(execution.binding)
