"""Identity-bound Wire lineage, isolated suspension tokens, no provider calls."""
import gc
import weakref

import pytest

from core import suspension as S
from core import wire_assignment_runtime as W
from test_agent_runaway_suspend_01_c1a import data_dir, store


def binding(checks, jobs):
    return W.Binding(lambda kind, name: checks.append((kind, name)),
                     lambda kind, work, state, receipt: jobs.append((kind, work, state, receipt)))


def test_equal_owner_tokens_do_not_share_wire_assignment_authority(store):
    assigned = store.capture(S.OWNER_SCOPE)
    ordinary = store.capture(S.OWNER_SCOPE)
    assert assigned == ordinary and assigned is not ordinary
    checks, jobs = [], []
    bound = binding(checks, jobs)
    W.attach(assigned, bound)
    W.verify(ordinary, 'tool', 'ordinary-owner-tool')
    assert checks == [] and W.binding_for(ordinary) is None
    W.verify(assigned, 'provider', 'work')
    assert checks == [('provider', 'work')]


def test_binding_cannot_be_replaced_by_another_assignment(store):
    token = store.capture(S.OWNER_SCOPE)
    first, other = binding([], []), binding([], [])
    W.attach(token, first)
    with pytest.raises(ValueError, match='another assignment'):
        W.attach(token, other)
    assert W.binding_for(token) is first


def test_explicit_child_token_inherits_the_same_binding(store):
    parent, child = store.capture(S.OWNER_SCOPE), store.capture(S.OWNER_SCOPE)
    checks, jobs = [], []
    W.attach(parent, binding(checks, jobs))
    W.inherit(parent, child)
    W.verify(child, 'tool', 'child-work')
    assert checks == [('tool', 'child-work')]


def test_finished_work_is_reported_from_a_supervisory_thread_without_ambient_authority(store):
    token = store.capture(S.OWNER_SCOPE)
    checks, jobs = [], []
    bound = binding(checks, jobs)
    W.attach(token, bound)
    assert W.observe_work('task', 'child-1', 'scheduled', token=token)
    assert W.observe_work('task', 'child-1', 'success', {'status': 'success'})
    assert bound.work_snapshot() == {('task', 'child-1'): 'success'}
    assert jobs[-1] == ('task', 'child-1', 'success', {'status': 'success'})
    assert W.observe_work('task', 'unrelated-job', 'error')
    assert len(jobs) == 2


def test_failed_receipt_prevents_more_admissions_and_is_not_a_success(store):
    token = store.capture(S.OWNER_SCOPE)
    def cannot_save(*args):
        raise OSError('synthetic unavailable receipt storage')
    bound = W.Binding(lambda *args: None, cannot_save)
    W.attach(token, bound)
    assert not W.observe_work('task', 'child-fault', 'scheduled', token=token)
    assert bound.tracking_fault
    with pytest.raises(W.AssignmentRefused, match='could not be saved'):
        W.verify(token, 'provider', 'no paid request')
    assert not W.observe_work('task', 'child-fault', 'cancelled')
    assert bound.work_snapshot()[('task', 'child-fault')] == 'cancelled'


def test_closed_assignment_never_admits_a_late_child_or_tool(store):
    token = store.capture(S.OWNER_SCOPE)
    bound = binding([], [])
    W.attach(token, bound)
    bound.close()
    with pytest.raises(W.AssignmentRefused, match='has ended'):
        W.verify(token, 'tool', 'late tool')


def test_binding_does_not_keep_an_unused_execution_token_alive(store):
    token = store.capture(S.OWNER_SCOPE)
    ref = weakref.ref(token)
    identity = id(token)
    W.attach(token, binding([], []))
    del token
    gc.collect()
    assert ref() is None and identity not in W._tokens
