"""Qt host for the existing Prime worker; Wire I/O stays off the GUI thread."""
import json
import os
import threading
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, Signal

from comms.wire_prime_execution import PREF_ENABLED, PrimeExecution
from core import emergency_stop, persistence
from tools.aivengers_wire import AivengersWireClient


class PrimeExecutionController(QObject):
    ready = Signal(object)
    problem = Signal(str)

    def __init__(self, window, store):
        super().__init__(window)
        import config
        self.window = window
        self.engine = PrimeExecution(store, AivengersWireClient(timeout=2),
            enabled=self.enabled, session_id=self.session_id,
            artifact_dir=Path(config.DATA_DIR) / 'wire-prime-reports')
        self.active = None
        self._worker = None
        self._terminal = None
        self._previous_chat = None
        self._io_busy = False
        self._closed = False
        self.ready.connect(self._launch)
        self.problem.connect(window.chat_widget.add_operator_message)
        self.timer = QTimer(self)
        self.timer.setInterval(2000)
        self.timer.timeout.connect(self.tick)
        if not os.environ.get('LUMINA_TESTING'):
            self.timer.start()

    def enabled(self):
        return not self._closed and bool(persistence.load().get(PREF_ENABLED, False))

    def session_id(self):
        listener = getattr(self.window, '_wire_listener', None)
        return listener.session_id if listener is not None and listener.is_running else None

    def idle(self):
        w = self.window
        worker = getattr(w, 'worker', None)
        return (self.active is None and not (worker is not None and worker.isRunning())
                and getattr(w, '_manual_compaction_thread', None) is None
                and getattr(w, '_context_rebuild_thread', None) is None
                and getattr(w, '_telegram_active_dispatch', None) is None
                and not getattr(w, '_telegram_origin_queue', ())
                and getattr(w, '_site_action_dialog', None) is None)

    def tick(self):
        if self._closed or self._io_busy or (not self.enabled() and not self.engine._attempts):
            return
        idle = self.idle()
        self._io_busy = True
        def run():
            try:
                execution = self.engine.tick(idle=idle)
                if self.engine.discovery_error:
                    self.problem.emit('Wire owner assignment discovery will retry: ' + self.engine.discovery_error)
                if execution is not None:
                    self.ready.emit(execution)
            except Exception as exc:
                self.problem.emit('Wire Prime intake is unavailable: ' + str(exc))
            finally:
                self._io_busy = False
        threading.Thread(target=run, name='wire-prime-intake', daemon=True).start()

    def _launch(self, execution):
        if not self.enabled() or not self.idle() or emergency_stop.is_latched():
            # No worker started. Retain the SAME queued lineage for later.
            threading.Thread(target=lambda: self.engine._move(execution, 'ready'),
                             name='wire-prime-defer', daemon=True).start()
            return
        from ui.main_window import AgentWorker
        from tools.memory import create_chat, save_chat_message
        from core.context import tag_untrusted
        w = self.window
        self.active = execution
        self._previous_chat = w._current_chat_id
        self._terminal = None
        try:
            chat_id = execution.row['details'].get('chat_id')
            if chat_id is None:
                chat_id = create_chat('Wire · ' + execution.assignment.task['title'])
            w._load_chat(chat_id, persist_as_last=False)
            if w._current_chat_id != chat_id:
                raise RuntimeError('Prime could not select the assignment chat.')
            # Do not call _on_user_message: it parses commands and consumes
            # the owner's pending draft/media. This turn carries its own data.
            parts = [{'type': 'text', 'text': execution.instruction}] + [
                {'type': 'text', 'text': tag_untrusted(label, text)}
                for label, text in execution.attachments]
            save_chat_message(chat_id, 'user', json.dumps(parts), metadata={
                'source': 'WIRE_OWNER_ASSIGNMENT', 'content_format': 'parts_v1',
                'wire_assignment': {'task_ref': execution.assignment.task_ref,
                                    'attempt_id': execution.attempt_id,
                                    'source_message_id': execution.assignment.source['id']}})
            w.chat_widget.add_user_message(execution.instruction, mode='anchor')
            w.chat_widget.set_turn_running(True)
            w.status_lbl.setText('Wire assignment · ' + execution.assignment.task['title'])
            w._live_bubble = w.chat_widget.create_live_bubble()
            w._context_generation.bump()
            w._wire_unread_pending = None
            worker = AgentWorker(w.agent, execution.instruction, w.signals,
                                 chat_id=chat_id, attachments=execution.attachments,
                                 suspension_token=execution.token)
            worker.wire_execution = execution
            worker.offer_recovery = False
            w.worker = self._worker = worker
            worker.finished.connect(self._worker_stopped)
            # The launch marker was durable before this signal. Save running
            # before start as well, so a crash never makes replay look safe.
            self.engine.started(execution, chat_id=chat_id)
            worker.start()
        except Exception as exc:
            self._terminal = ('', 'error', str(exc), False)
            if self._worker is None or not self._worker.isRunning():
                self._worker_stopped()

    def finish(self, response, *, cancelled=False, error=None):
        if self.active is None:
            return False
        worker = self._worker
        self._terminal = (response or '', error or getattr(worker, 'turn_outcome', None),
                          getattr(worker, 'turn_failure_class', None), cancelled)
        return True

    def _worker_stopped(self):
        if self.active is None:
            return
        execution, terminal = self.active, self._terminal
        if terminal is None:
            terminal = ('', 'error', 'Worker ended without a terminal signal.', False)
        self.active = None
        self._worker = None
        self._terminal = None
        previous, self._previous_chat = self._previous_chat, None
        w = self.window
        # Restore only the view we borrowed. Draft/media were never consumed
        # or overwritten, including edits made while the Wire turn ran.
        if previous is not None and w._current_chat_id == execution.row['details'].get('chat_id'):
            w._load_chat(previous, persist_as_last=False)
        drain = getattr(w, '_drain_telegram_origin_queue', None)
        if callable(drain):
            QTimer.singleShot(0, drain)
        def record():
            try:
                if execution.row['phase'] == 'launching':
                    self.engine.launch_failed(execution, terminal[2] or terminal[1])
                else:
                    self.engine.root_finished(execution, terminal[0], outcome=terminal[1],
                                              failure_class=terminal[2], cancelled=terminal[3])
            except Exception as exc:
                execution.fault = 'Outcome persistence failed: ' + str(exc)
                execution.binding.close()
                self.problem.emit('Wire outcome could not be saved: ' + str(exc))
        threading.Thread(target=record, name='wire-prime-outcome', daemon=True).start()

    def retry(self, intake_id):
        def run():
            try:
                self.engine.store.retry_diagnostic(intake_id)
            except Exception as exc:
                self.problem.emit('Wire lookup could not be retried: ' + str(exc))
        threading.Thread(target=run, name='wire-prime-lookup', daemon=True).start()

    def protect_execution_rows(self, rows):
        root = str(Path(self.engine.client.state_dir).resolve())
        panel = getattr(self.window, 'wire_panel', None)
        if panel is not None:
            panel.set_execution_tasks({row['task_ref'] for row in rows if row['relay_root'] == root})

    def may_release_without_execution(self, task_ref):
        root = str(Path(self.engine.client.state_dir).resolve())
        return not any(row['task_ref'] == task_ref and row['relay_root'] == root
                       for row in self.engine.store.execution_list())

    def close(self):
        self._closed = True
        self.timer.stop()
        if self._worker is not None and self._worker.isRunning():
            self._worker.request_cancel()
        self.engine.close()
