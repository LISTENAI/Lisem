"""Run-bound classic Bluetooth audio gateway and sink.

The remote device executes its own Bluetooth stack. PCM is signed 16-bit
little-endian; recording frames carry the radio's virtual half-microsecond time.
"""
from contextlib import AbstractContextManager

from ._wait import ObservationDeadline
from .errors import CompatibilityError, DeliveryUnknown, Rejected, StaleRun, preserve_exception


def _budget(run, action, timeout):
    if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 0 < timeout <= 120:
        raise ValueError("Classic Bluetooth timeout must be >0 and <=120 seconds")
    return ObservationDeadline(run, "Classic Bluetooth " + action, timeout)


class ClassicBluetooth(AbstractContextManager):
    """One owned virtual phone or audio sink. Bonds persist in this instance only."""

    def __init__(self, run):
        self.run = run
        self.peer = None
        self.closed = False

    def __enter__(self):
        self._open(_budget(self.run, "open", 5))
        return self

    def __exit__(self, typ, exc, tb):
        try:
            self.close()
        except BaseException as cleanup:
            preserve_exception(exc, cleanup)

    def _check(self):
        if self.run.retired or self.run.instance.current_run is not self.run:
            raise StaleRun("The handle belongs to an earlier run")
        if self.closed:
            raise Rejected("Classic Bluetooth gateway is closed")
        if "classic_hfp" not in self.run.instance.worker.features:
            raise CompatibilityError("Worker does not support classic Bluetooth HFP")

    def _rpc(self, params, budget, *, check_response=True):
        self._check()
        budget.check(params["action"])
        # Do not copy PCM or protocol data into ordinary operation evidence.
        result = self.run._call("classic", params, _record=False,
                              mutation=params["action"] not in ("status", "capabilities"),
                              timeout=min(5, budget.remaining()), _deadline=budget.expires)
        if check_response:
            budget.check(params["action"])
        return result

    def _open(self, budget):
        self._check()
        if self.peer is None:
            value = self._rpc({"action": "open"}, budget, check_response=False)
            self.peer = value["peer"]
            self.run.tasks.append(self)
            try:
                budget.check("open")
            except BaseException as original:
                try:
                    self.close()
                except BaseException as cleanup:
                    preserve_exception(original, cleanup)
                raise

    def _call(self, action, budget, **params):
        self._open(budget)
        return self._rpc(dict(params, action=action, peer=self.peer), budget)

    def capabilities(self, *, timeout=5):
        return self._rpc({"action": "capabilities"}, _budget(self.run, "capabilities", timeout))

    def status(self, *, timeout=5):
        return self._call("status", _budget(self.run, "status", timeout))

    def connect(self, address, *, timeout=30):
        """Wait for authenticated, encrypted HFP service-level connection."""
        budget = _budget(self.run, "connect", timeout)
        state = self._call("status", budget)
        if state.get("active"):
            raise Rejected("Classic Bluetooth connection is active")
        try:
            value = self._call("connect", budget, address=address)
            connection = HFPConnection(self, value["connection"])
            connection._wait(budget, lambda s: s.get("encrypted") and s.get("slc"))
            return connection
        except BaseException as original:
            # A failed/unknown submission must not leave an unowned live phone.
            try:
                self.close()
            except BaseException as cleanup:
                preserve_exception(original, cleanup)
            raise

    def listen(self, *, timeout=5):
        """Make an A2DP Sink discoverable; return before the guest connects.

        The guest performs inquiry, pairing and AVDTP negotiation. Use the
        returned handle to observe progress or explicitly record SBC media.
        """
        self._check()
        if "classic_a2dp" not in self.run.instance.worker.features:
            raise CompatibilityError("Worker does not support classic Bluetooth A2DP")
        budget = _budget(self.run, "listen", timeout)
        if self._call("status", budget).get("active"):
            raise Rejected("Classic Bluetooth connection is active")
        try:
            value = self._call("listen", budget)
            return A2DPSink(self, value["connection"])
        except BaseException as original:
            try:
                self.close()
            except BaseException as cleanup:
                preserve_exception(original, cleanup)
            raise

    def forget(self, *, timeout=5):
        """Remove this instance's peer bond while disconnected."""
        return self._call("forget", _budget(self.run, "forget", timeout))

    def cancel(self):
        self.close()

    def close(self, *, timeout=5):
        if self.closed:
            return
        if self.peer is not None:
            value = self._call("close", _budget(self.run, "close", timeout))
            if value.get("active"):
                raise DeliveryUnknown("Classic Bluetooth cancellation was not confirmed")
        self.closed = True


class _Connection:
    """An identity-bound link; reset/reconnect invalidates this handle."""

    def __init__(self, gateway, identifier):
        self.gateway, self.id = gateway, identifier

    def _call(self, action, budget, **params):
        return self.gateway._call(action, budget, connection=self.id, **params)

    def _state(self, budget):
        state = self.gateway._call("status", budget)
        if state.get("connection") != self.id:
            raise StaleRun("The Bluetooth connection has been replaced")
        return state

    def _wait(self, budget, predicate):
        while True:
            state = self._state(budget)
            if state.get("error"):
                raise Rejected(state["error"])
            if predicate(state):
                return state
            if not state.get("active"):
                raise Rejected("Bluetooth connection ended before completion")
            budget.pause()

    def status(self, *, timeout=5):
        return self._state(_budget(self.gateway.run, "status", timeout))

    def disconnect(self, *, timeout=10):
        budget = _budget(self.gateway.run, "disconnect", timeout)
        state = self._state(budget)
        if not state.get("active"):
            return state
        if not state.get("paged", True):
            return self._call("cancel", budget)
        self._call("disconnect", budget)
        return self._wait(budget, lambda s: not s.get("active"))


class HFPConnection(_Connection):
    """An authenticated HFP service and synchronous audio stream."""

    def wait_audio(self, *, timeout=10):
        return self._wait(_budget(self.gateway.run, "audio", timeout), lambda s: s.get("audio_ready"))

    def start_audio(self, *, timeout=10):
        """Establish a new synchronous stream on the existing HFP service."""
        budget = _budget(self.gateway.run, "start audio", timeout)
        self._call("audio_start", budget)
        return self._wait(budget, lambda s: s.get("audio_ready"))

    def stop_audio(self, *, timeout=10):
        """Wait for actual LMP removal; retain already recorded frames.

        Unsent PCM is cancelled and counted. A new stream resets the codec
        history; each recorded frame carries its stream identifier and rate.
        """
        budget = _budget(self.gateway.run, "stop audio", timeout)
        self._call("audio_stop", budget)
        return self._wait(budget, lambda s: not s.get("audio_ready"))

    def call(self, state, *, timeout=5):
        """Signal a phone-side incoming/outgoing/alerting/active/idle call state."""
        if state not in ("incoming", "outgoing", "alerting", "active", "idle"):
            raise ValueError("Invalid phone call state")
        return self._call("call", _budget(self.gateway.run, "call", timeout), state=state)

    def gain(self, target, value, *, timeout=5):
        if target not in ("speaker", "microphone") or type(value) is not int or not 0 <= value <= 15:
            raise ValueError("HFP gain requires speaker/microphone and an integer 0..15")
        return self._call("gain", _budget(self.gateway.run, "gain", timeout), target=target, value=value)

    def write_audio(self, pcm, *, timeout=5):
        """Enqueue 1..384 s16le samples at status()["audio"]["rate"].

        CVSD uses 8000 Hz and mSBC uses 16000 Hz. A full queue rejects the
        whole write; wait_audio() establishes the stream before sending PCM.
        """
        data = bytes(pcm)
        if not data or len(data) % 2 or len(data) > 768:
            raise ValueError("PCM must contain 1..384 complete s16le samples")
        return self._call("audio_write", _budget(self.gateway.run, "write audio", timeout), pcm=data.hex())

    def record_audio(self, enabled=True, *, timeout=5):
        """Enable bounded lossless recording. Overflow is an explicit link error."""
        if type(enabled) is not bool:
            raise TypeError("enabled must be a bool")
        return self._call("audio_record", _budget(self.gateway.run, "record audio", timeout), enabled=enabled)

    def read_audio(self, *, timeout=5):
        """Consume up to eight actual decoded radio frames, with virtual times."""
        result = self._call("audio_read", _budget(self.gateway.run, "read audio", timeout))
        return [dict(frame, pcm=bytes.fromhex(frame["pcm"])) for frame in result["frames"]]



class A2DPSink(_Connection):
    """Owned discovery/listening session and its single incoming A2DP link.

    Playback is decoded SBC PCM. No audio is stored unless recording is
    explicitly enabled; draining frames does not advance virtual time.
    """

    def wait_stream(self, *, timeout=30):
        return self._wait(_budget(self.gateway.run, "A2DP stream", timeout),
                          lambda s: s.get("encrypted") and
                          s.get("sink", {}).get("state") == "streaming")

    def record_audio(self, enabled=True, *, timeout=5):
        if type(enabled) is not bool:
            raise TypeError("enabled must be a bool")
        return self._call("media_record", _budget(self.gateway.run, "record media", timeout),
                          enabled=enabled)

    def read_audio(self, *, timeout=5):
        """Consume up to eight frames, each with rate, channels and RTP timestamp."""
        result = self._call("media_read", _budget(self.gateway.run, "read media", timeout))
        return [dict(frame, pcm=bytes.fromhex(frame["pcm"])) for frame in result["frames"]]

    def button(self, key, pressed=True, *, timeout=5):
        """Send one AVRCP key edge and wait for its actual remote response.

        Pair every press with a release. Accepted means the remote acknowledged
        this command; application playback remains firmware-defined.
        """
        if "classic_avrcp" not in self.gateway.run.instance.worker.features:
            raise CompatibilityError("Worker does not support AVRCP")
        if key not in ("play", "pause", "stop", "next", "previous"):
            raise ValueError("Unsupported AVRCP button")
        if type(pressed) is not bool:
            raise TypeError("pressed must be a bool")
        budget = _budget(self.gateway.run, "AVRCP button", timeout)
        state = self._call("remote_button", budget, key=key, pressed=pressed)
        operation = state["remote"]["operation"]
        def completed(value):
            remote = value["remote"]
            if remote["operation"] != operation:
                raise StaleRun("AVRCP operation was replaced")
            return not remote["pending"]
        state = self._wait(budget, completed)
        if not state["remote"]["accepted"]:
            raise Rejected(state["remote"].get("error") or "Remote rejected AVRCP command")
        return state

    def volume(self, value, *, timeout=5):
        """Set local rendering volume (0..127); notify a registered remote.

        Recorded PCM remains the unscaled decoded media stream.
        """
        if "classic_avrcp" not in self.gateway.run.instance.worker.features:
            raise CompatibilityError("Worker does not support AVRCP")
        if type(value) is not int or not 0 <= value <= 127:
            raise ValueError("Volume must be an integer in 0..127")
        return self._call("remote_volume", _budget(self.gateway.run, "AVRCP volume", timeout),
                          value=value)
