from types import SimpleNamespace
import pytest
from lisem.classic import ClassicBluetooth
from lisem.errors import ObservationTimeout, Rejected, StaleRun
import lisem._wait as waiting


class Clock:
    now = 0.0
    def monotonic(self): return self.now
    def sleep(self, duration): self.now += duration


class Run:
    id = 'run'
    retired = False
    def __init__(self):
        self.tasks, self.calls = [], []
        self.instance = SimpleNamespace(current_run=self, worker=SimpleNamespace(features={'classic_hfp', 'classic_a2dp'}))
        self.state = {'active': False, 'peer': 'phone', 'connection': 'link', 'error': ''}
    def _call(self, method, params, **kwargs):
        assert method == 'classic'
        self.calls.append((params, kwargs))
        action = params['action']
        if action == 'connect': self.state.update(active=True, encrypted=True, slc=True)
        if action == 'listen': self.state.update(active=True, encrypted=False, sink={'state':'idle'})
        if action in ('close', 'disconnect'): self.state['active'] = False
        if action == 'audio_read': return {'frames': [{'half_microseconds': 12345, 'pcm': 'ffff0100'}]}
        return dict(self.state)


def test_owner_pcm_and_stale_identity():
    run = Run()
    with ClassicBluetooth(run) as gateway:
        link = gateway.connect('12:34:56:78:90:AB')
        link.record_audio()
        link.write_audio(b'\xff\xff\x01\x00')
        assert link.read_audio() == [{'half_microseconds': 12345, 'pcm': b'\xff\xff\x01\x00'}]
        for params, options in run.calls:
            assert options['_record'] is False
            if params['action'] not in ('open',): assert params['peer'] == 'phone'
            if params['action'].startswith('audio_'): assert params['connection'] == 'link'
        with pytest.raises(ValueError): link.gain('speaker', 16)
        with pytest.raises(ValueError): link.write_audio(b'1')
        run.state['connection'] = 'replacement'
        with pytest.raises(StaleRun): link.status()
    assert not run.state['active']
    assert run.calls[-1][0]['action'] == 'close'


def test_connect_failure_cleans_up_without_masking_reason():
    run = Run()
    run.state['error'] = 'Authentication failed'
    gateway = ClassicBluetooth(run)
    with pytest.raises(Rejected, match='Authentication failed'):
        gateway.connect('12:34:56:78:90:AB')
    assert run.calls[-1][0]['action'] == 'close'
    assert gateway.closed


def test_late_success_rejected_and_owned_link_cancelled(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(waiting, 'time', clock)
    run = Run()
    original = run._call
    def call(method, params, **options):
        result = original(method, params, **options)
        if params['action'] == 'connect': clock.now += .11
        return result
    run._call = call
    gateway = ClassicBluetooth(run)
    with pytest.raises(ObservationTimeout): gateway.connect('12:34:56:78:90:AB', timeout=.1)
    assert run.calls[-1][0]['action'] == 'close'
    assert run.calls[-1][1]['_deadline'] == pytest.approx(5.11)


def test_old_run_does_not_open_peer():
    run = Run()
    run.instance.current_run = object()
    with pytest.raises(StaleRun): ClassicBluetooth(run).connect('12:34:56:78:90:AB')
    assert not run.calls


def test_late_open_retains_identity_for_cleanup(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(waiting, 'time', clock)
    run = Run()
    original = run._call

    def call(method, params, **options):
        result = original(method, params, **options)
        if params['action'] == 'open':
            clock.now += 6
        return result

    run._call = call
    gateway = ClassicBluetooth(run)
    with pytest.raises(ObservationTimeout):
        gateway.__enter__()
    assert gateway.closed
    assert run.calls[-1][0] == {'action': 'close', 'peer': 'phone'}


def test_second_connect_preserves_existing_connection():
    run = Run()
    with ClassicBluetooth(run) as gateway:
        link = gateway.connect('12:34:56:78:90:AB')
        with pytest.raises(Rejected, match='connection is active'):
            gateway.connect('12:34:56:78:90:AC')
        assert link.status()['active']
        assert not gateway.closed


def test_audio_removal_waits_for_peer_and_preserves_acl(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(waiting, 'time', clock)
    run = Run()
    original = run._call
    pending = []

    def call(method, params, **options):
        result = original(method, params, **options)
        if params['action'] == 'audio_stop':
            pending.append(clock.now + .2)
        if params['action'] == 'status' and pending and clock.now >= pending[0]:
            run.state['audio_ready'] = False
            result['audio_ready'] = False
        return result

    run._call = call
    with ClassicBluetooth(run) as gateway:
        link = gateway.connect('12:34:56:78:90:AB')
        run.state['audio_ready'] = True
        state = link.stop_audio(timeout=1)
        assert clock.now >= .2
        assert state['active'] and not state['audio_ready']
        assert not any(p['action'] in ('disconnect', 'close') for p, _ in run.calls)


def test_sink_listens_without_fabricating_connection():
    run = Run()
    with ClassicBluetooth(run) as peer:
        sink = peer.listen()
        assert not sink.status()['encrypted']
        assert not hasattr(sink, 'write_audio')
        sink.record_audio()
        assert run.calls[-1][0]['action'] == 'media_record'
        with pytest.raises(Rejected, match='connection is active'):
            peer.listen()
        assert not peer.closed
        run.state.update(encrypted=True, sink={'state':'streaming'})
        assert sink.wait_stream()['encrypted']
        run.state['connection'] = 'next'
        with pytest.raises(StaleRun): sink.status()


def test_sink_deadline_retains_owner_for_cancellation(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(waiting, 'time', clock)
    run = Run()
    with ClassicBluetooth(run) as peer:
        sink = peer.listen()
        with pytest.raises(ObservationTimeout): sink.wait_stream(timeout=.1)
        assert sink.status()['active']
    assert run.calls[-1][0]['action'] == 'close'


def test_remote_control_waits_for_matching_response(monkeypatch):
    clock = Clock()
    monkeypatch.setattr(waiting, 'time', clock)
    run = Run()
    run.instance.worker.features.add('classic_avrcp')
    original = run._call
    operation = 0
    def call(method, params, **options):
        nonlocal operation
        if params['action'] == 'remote_button':
            operation += 1
            run.state['remote'] = dict(operation=operation, pending=True, accepted=False)
        if params['action'] == 'status' and clock.now >= .2 and 'remote' in run.state:
            run.state['remote'].update(pending=False, accepted=True)
        return original(method, params, **options)
    run._call = call
    with ClassicBluetooth(run) as peer:
        sink = peer.listen()
        assert sink.button('play')['remote']['accepted']
        assert clock.now >= .2
        sink.button('play', False)
        sink.volume(90)
        assert run.calls[-1][0]['value'] == 90
        with pytest.raises(ValueError): sink.volume(128)
        with pytest.raises(ValueError): sink.volume(True)
        with pytest.raises(ValueError): sink.button('seek')
        with pytest.raises(TypeError): sink.button('play', 1)
        for params, _ in run.calls:
            if params['action'].startswith('remote_'):
                assert params['peer'] == 'phone' and params['connection'] == 'link'


@pytest.mark.parametrize('error', ['', 'AVRCP command response timed out'])
def test_remote_rejection_is_not_playback_success(error):
    run = Run()
    run.instance.worker.features.add('classic_avrcp')
    run.state['remote'] = dict(operation=1, pending=False, accepted=False, error=error)
    with ClassicBluetooth(run) as peer:
        sink = peer.listen()
        with pytest.raises(Rejected, match=error or 'Remote rejected'):
            sink.button('pause')
