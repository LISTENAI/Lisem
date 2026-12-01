#!/usr/bin/env python3
"""VenusA PCM controls consume real Codec events and preserve strict capture."""
import base64
import json
import struct
import time
import wave

from qemu_test import Machine, ROOT

OUTPUT = ROOT / 'artifacts/qemu' / ('venusa-pcm-' + time.strftime('%Y%m%d-%H%M%S'))
APC, CODEC, CLOCK = 0x44700000, 0x44800000, 0x43100034


def main():
    m = Machine(OUTPUT, board='venusa-rd-evb', desktop=True, budget_ns=12_000_000_000)
    try:
        def get(name):
            return json.loads(m.qmp_command('qom-get', {'path': '/machine', 'property': name}))

        def set_value(name, value, error=False):
            return m.qmp_command('qom-set', {'path': '/machine', 'property': name,
                                           'value': value}, error=error)

        def state():
            return get('x-lisa-snapshot')['audio_input']

        values = [1000, -1000, 2000, -2000, 32767, -32768, 0, 17]
        path = OUTPUT / 'source.wav'
        with wave.open(str(path), 'wb') as f:
            f.setparams((1, 2, 16000, 0, 'NONE', 'PCM'))
            f.writeframes(struct.pack('<8h', *values))
        source = json.dumps({'path': str(path), 'offset': 44, 'length': 16})
        set_value('x-lisa-audio-file', source)
        first = state()['sequence']
        assert state()['status'] == 'running' and state()['consumed'] == 0
        set_value('x-lisa-audio-file', source, error=True)
        set_value('x-lisa-audio-input-cancel', str(first + 1), error=True)
        m.command('clock_step 1000000')
        assert state()['consumed'] == 0  # No ADC clocks: nothing consumed.
        m.write(CLOCK, m.read(CLOCK) | 0xc600)
        m.write(APC, 3)
        m.write(APC + 0x18, 0x02070007)
        m.write(CODEC, 3)
        m.write(CODEC + 0x1c, 0xfc3)
        m.write(CODEC + 4, 0x793)
        for value in values:
            m.command('clock_step 62500')
            assert m.read(CODEC + 0x50) == (value << 8) & 0xffffff
        assert state()['status'] == 'completed' and state()['consumed'] == 8
        set_value('x-lisa-audio-file', source)
        second = state()['sequence']
        assert second == first + 1
        set_value('x-lisa-audio-input-cancel', str(first), error=True)
        m.command('clock_step 62500')
        set_value('x-lisa-audio-input-cancel', str(second))
        m.command('clock_step 62500')
        assert state()['status'] == 'cancelled' and state()['consumed'] == 1
        assert m.read(CODEC + 0x50) == 0
        set_value('x-lisa-audio-file', source)
        m.qmp_command('system_reset')
        assert state()['status'] == 'failed' and 'reset' in state()['error']
        assert state()['consumed'] == 0
        for invalid in ('{}', source[:-1] + ',"extra":1}',
                        json.dumps({'path': str(OUTPUT), 'offset': 44, 'length': 16}),
                        json.dumps({'path': str(path), 'offset': 44, 'length': 18}),
                        json.dumps({'path': str(path), 'offset': -1, 'length': 16})):
            set_value('x-lisa-audio-file', invalid, error=True)
        print('VenusA PCM injection: actual ADC bytes, clocks, sequence/cancel/reset and bounds: PASS')

        tap = 'x-lisa-audio-record'
        set_value(tap, 'start')
        initial = get(tap)
        sequence = initial['sequence']
        set_value(tap, 'start', error=True)
        m.write(CLOCK, m.read(CLOCK) | 0xc600)
        m.write(APC, 3)
        m.write(APC + 0x0c, 1)
        for a, b in zip(values[::2], values[1::2]):
            m.write(APC + 0x34, (a & 65535) | ((b & 65535) << 16))
        m.write(CODEC, 3)
        m.write(CODEC + 0x34, 0)
        m.write(CODEC + 0x38, 0x10)
        m.write(CODEC + 0x44, 1)
        m.write(CODEC + 0x2c, 0x63)
        for _ in values:
            m.command('clock_step 62500')
        m.write(CODEC + 0x2c, 3)
        block = get(tap)
        frames = list(struct.iter_unpack('<QIhBB', base64.b64decode(block['data'])))
        assert [f[2] for f in frames] == values, frames
        assert all(f[1] == 16000 and f[3:] == (0, 0) for f in frames)
        assert [f[0] - initial['started_ns'] for f in frames] == [62500 * i for i in range(1, 9)]
        set_value(tap, str(sequence + 1), error=True)
        set_value(tap, str(sequence))
        assert not get(tap)['active']
        set_value(tap, 'start')
        m.qmp_command('system_reset')
        assert 'reset' in get(tap)['error']

        # A stalled observer must fail explicitly instead of overwriting data.
        set_value(tap, 'start')
        m.write(CLOCK, m.read(CLOCK) | 0xc600)
        m.write(APC, 3)
        m.write(APC + 0x0c, 1)
        m.write(CODEC, 3)
        m.write(CODEC + 0x2c, 0x63)
        m.command('clock_step 4100000000')
        overflow = get(tap)
        assert not overflow['active'] and 'overflow' in overflow['error']
        assert overflow['remaining'] + len(base64.b64decode(overflow['data'])) == 1024 * 1024
        assert get('x-lisa-snapshot')['audio_output']['samples'] > 65536
        print('VenusA raw DAC tap: actual samples/timestamps, PA independence, sequence, reset and overflow: PASS')

        set_value(tap, 'start')
        time.sleep(5.2)  # Host lease expiry must not advance virtual time.
        expired = get(tap)
        assert not expired['active'] and 'timed out' in expired['error']
        assert expired['virtual_ns'] == expired['started_ns']
        m.qmp_command('system_reset')
        set_value('x-lisa-audio-file', source)
        m.write(CLOCK, m.read(CLOCK) | 0xc600)
        m.write(APC, 3)
        m.write(APC + 0x18, 0x02070007)
        m.write(CODEC, 3)
        m.write(CODEC + 0x1c, 0xfc3)
        m.write(CODEC + 4, 0x790)  # Actual 8 kHz ADC cannot consume 16 kHz PCM.
        m.command('clock_step 125000')
        assert state()['status'] == 'failed' and 'rate' in state()['error']
        assert state()['consumed'] == 0
        print('VenusA PCM host lease and actual ADC rate mismatch: PASS')

        # Digital echo taps valid FIFO transfers before Codec mute and gain.
        # An empty TX FIFO does not insert additional words into RX1.
        for mute, gain in ((0, 225), (0x40, 225), (0, 213)):
            m.qmp_command('system_reset')
            m.write(CLOCK, m.read(CLOCK) | 0xc600)
            m.write(APC, 3)
            m.write(APC + 0x0c, 9)
            m.write(APC + 0x1c, 0x10000009)
            words = [0xfc1803e8, 0xf83007d0, 0x80007fff, 0x00110000,
                     0x7f00ff00, 0x0001ffff, 0x1234edcc, 0x5678a988]
            for word in words:
                m.write(APC + 0x34, word)
            m.write(CODEC + 0x30, gain)
            m.write(CODEC + 0x34, mute)
            m.write(CODEC + 0x2c, 0x63)
            m.command('clock_step 2000000')
            m.write(CODEC + 0x2c, 3)
            assert m.read(APC + 0x1c) == 0x10000081
            assert [m.read(APC + 0x50) for _ in words] == words
            assert m.read(APC + 0x1c) == 0x10000001
        print('VenusA DAC digital echo: exact PCM, mute/gain independence, no underrun padding: PASS')
    finally:
        m.close()


if __name__ == '__main__':
    main()
