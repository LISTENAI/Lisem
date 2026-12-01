#!/usr/bin/env python3
"""Exercise ARCS GPIO and pad routing using QEMU's independent qtest interface."""
import json
import time

from qemu_test import Machine, ROOT

OUTPUT = ROOT / 'artifacts/qemu' / ('gpio-tests-' + time.strftime('%Y%m%d-%H%M%S'))


def pulls(board):
    venusa = board.startswith('venusa')
    base = 0x43600000 if venusa else 0x46700000
    mux = (0x44100000 if venusa else 0x47500000) + 2 * 4
    bit = 1 << 2
    m = Machine(OUTPUT / ('pulls-' + board), board=board)
    try:
        def value():
            return bool(m.read(base + 0x20) & bit)

        floating = value()
        m.write(base + 0x54, 7 << 8)
        m.write(base + 0x50, bit)
        m.write(base + 0x44, bit)
        m.write(base + 0x40, bit)
        assert not value()
        m.write(base + 0x64, bit)
        m.write(base + 0x44, 0)
        assert value() and m.read(base + 0x64) & bit
        m.write(base + 0x64, bit)
        m.write(base + 0x44, 0)
        assert not m.read(base + 0x64) & bit  # No synthetic repeated edge.
        m.input(2, 0)
        assert not value()  # Strong low overrides the pull-up.
        m.input(2, -1)
        assert value()
        m.write(base + 0x44, bit)
        m.input(2, 1)
        assert value()  # Strong high overrides the pull-down.
        m.input(2, -1)
        assert not value()
        m.command('set_irq_in /machine/soc pad-pull 2 1')
        assert value()  # External bias overrides the weak on-chip bias.
        m.input(2, 0)
        assert not value()
        m.input(2, -1)
        assert value()
        m.command('set_irq_in /machine/soc pad-pull 2 -1')
        assert not value()
        # Non-GPIO selection withdraws the GPIO pull. Explicit pad pull
        # overrides remain effective independently of the selected function.
        m.write(mux, 5)
        assert value() == floating
        m.write(mux, 5 | 0x60000)
        assert value()
        m.write(mux, 5 | 0x50000)
        assert value() == venusa
        m.write(mux, 0)
        assert not value()
        m.input(2, 1)
        m.qmp_command('system_reset')
        assert value()  # Reset cannot disconnect the external source.
        assert m.read(base + 0x40) == (0xffffffff if venusa else 0)
        assert m.read(base + 0x44) == 0
        m.input(2, -1)
        assert value() == floating
    finally:
        m.close()
    print(board + ': GPIO pulls, active drive/release, pad mux, IRQ and reset: PASS')


def venusa_input_latch():
    m = Machine(OUTPUT / 'venusa-input-latch', board='venusa-rd-evb')
    base, mux, bit = 0x43600000, 0x44100008, 4
    try:
        def value():
            return bool(m.read(base + 0x20) & bit)

        assert m.read(base + 0x40) == 0xffffffff
        m.write(base + 0x40, bit)
        m.write(base + 0x44, bit)
        assert not value()
        m.write(base + 0x28, bit)
        m.write(base + 0x30, bit)
        assert m.read(base + 0x24) == bit and not value()
        m.write(base + 0x28, 0)
        m.write(mux, 0x1d80000)  # Force pad output high and input buffer on.
        assert value()
        m.write(base + 0x28, bit)
        m.write(mux, 0x1580000)  # Low pad cannot overwrite output-mode DATAIN.
        assert value()
        m.write(base + 0x28, 0)
        assert not value()
        m.write(mux, 0x160000)  # Pull-up, forced input buffer off.
        assert not value()
        m.write(mux, 0x1e0000)
        assert value()
        m.write(mux, 0x1d0000)
        assert not value()
        m.write(mux, 0x1d0005)  # Non-GPIO selection disconnects DATAIN high.
        assert value()
        m.write(mux, 0x60000)
        m.write(0x43100014, 1 << 11)
        assert value() and m.read(base + 0x40) == 0xffffffff
        m.write(mux, 0x50000)
        assert not value()
    finally:
        m.close()
    print('VenusA: DATAIN latch, input buffer, mux isolation and GPIO reset: PASS')


def main():
    for board in ('arcs-mini', 'venusa-rd-evb'):
        pulls(board)
    venusa_input_latch()
    m = Machine(OUTPUT / 'functional')
    try:
        m.command('irq_intercept_out /machine/soc pad-out')
        for bank, base in enumerate((0x46700000, 0x46800000)):
            first = bank * 32
            m.write(base + 0x50, 0)
            # The Mini panel drives TE low while asleep.
            inputs = 0xffffffff & ~(1 << 27) if bank == 0 else 0xffffffff
            assert m.read(base + 0x20) == inputs
            assert all(m.pins.get(first + p, 0) == bool(inputs & (1 << p)) for p in range(32))
            m.write(base + 0x28, 0x80000001)
            assert m.read(base + 0x20) == inputs & 0x7ffffffe
            assert not m.pins[first] and not m.pins[first + 31]
            m.write(base + 0x30, 0x80000001)
            assert m.read(base + 0x24) == 0x80000001
            assert m.pins[first] and m.pins[first + 31]
            m.write(base + 0x2c, 0x80000000)
            assert m.read(base + 0x24) == 1 and not m.pins[first + 31]
            assert m.read(base + 0x2c) == m.read(base + 0x30) == 0
            # A selected peripheral without a connected signal leaves the pad
            # undriven; OEN/value overrides can force its output independently.
            mux = 0x47500000 + 4 * (first + 31)
            m.write(mux, 5)
            assert m.pins[first + 31]
            m.write(mux, 5 | 0x400000)
            assert not m.pins[first + 31]
            m.write(mux, 5 | 0x400000 | 0x1800000)
            assert m.pins[first + 31]
            m.write(mux, 0)
            assert not m.pins[first + 31]
            m.write(base + 0x28, 0)
            # Falling/rising/both edges are latched; identical input levels
            # cannot create an edge. Enable/ack do not replace the pin level.
            irq_pending = 0xe0021000 + 4 * (37 + bank)
            for mode in (5, 6, 7):
                m.input(first, 1)
                m.write(base + 0x54, mode)
                m.write(base + 0x64, 1)
                m.write(base + 0x50, 1)
                m.input(first, 1)
                assert m.read(base + 0x64) == 0
                m.input(first, 0)
                assert m.read(base + 0x64) == (0 if mode == 6 else 1)
                m.write(base + 0x64, 1)
                m.input(first, 0)
                assert m.read(base + 0x64) == 0
                m.input(first, 1)
                assert m.read(base + 0x64) == (0 if mode == 5 else 1)
            assert m.command('readb 0x%x' % irq_pending) == 1
            m.write(base + 0x50, 0)
            assert m.command('readb 0x%x' % irq_pending) == 0
            assert m.read(base + 0x64) == 1
            # Active level reasserts after W1C, then clears when inactive.
            for mode, active in ((2, 1), (3, 0)):
                m.write(base + 0x54, mode)
                m.input(first, active)
                m.write(base + 0x64, 1)
                assert m.read(base + 0x64) == 1
                m.input(first, not active)
                assert m.read(base + 0x64) == 0
            # Repeated ECLIC input must preserve edge latches, but must also
            # restore software-cleared pending on a still-active level line.
            m.write(base + 0x54, 2); m.write(base + 0x50, 1)
            m.input(first, 1)
            for trigger in (0, 2, 6):
                m.command('writeb 0x%x %d' % (irq_pending + 2, trigger))
                m.command('writeb 0x%x 0' % irq_pending)
                m.write(base + 0x50, 1)  # Send the identical high input again.
                assert m.command('readb 0x%x' % irq_pending) == (trigger == 0)
                m.input(first, 0)
                assert m.command('readb 0x%x' % irq_pending) == (trigger == 6)
                m.input(first, 1)
                assert m.command('readb 0x%x' % irq_pending) == 1
            m.command('writeb 0x%x 0' % (irq_pending + 2))
            m.write(base + 0x54, 0)
        m.write(0x481000fc, 0x12345678)
        assert m.read(0x481000fc) == 0x12345678
        m.qmp_command('system_reset')
        for bank, base in enumerate((0x46700000, 0x46800000)):
            inputs = 0xffffffff & ~(1 << 27) if bank == 0 else 0xffffffff
            assert m.read(base + 0x20) == inputs
            for offset in (0x24, 0x28, 0x50, 0x54, 0x64):
                assert m.read(base + offset) == 0
        assert m.read(0x481000fc) == 0
        assert m.read(0x475000fc) == 0
    finally:
        m.close()
    print('GPIO banks, pin routing, edge/level IRQ, W1C and reset: PASS')
    for suffix, command, address in (
            ('reserved', 'readl 0x46700000', '0x46700000'),
            ('width', 'writeb 0x46700050 0', '0x46700050'),
            ('pad-range', 'readl 0x47500100', '0x47500100')):
        m = Machine(OUTPUT / suffix)
        try:
            try:
                m.command(command)
            except EOFError:
                pass
            else:
                raise AssertionError('Invalid MMIO was accepted')
            assert m.process.wait(timeout=5) == 1
            assert address in (m.directory / 'qemu.log').read_text()
            report = json.loads((m.directory / 'report.json').read_text())
            assert report['status'] == 'unsupported-mmio'
        finally:
            m.close()
    print('Reserved GPIO/PinMux registers and invalid widths: PASS')


if __name__ == '__main__':
    main()
