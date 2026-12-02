#!/usr/bin/env python3
"""DM clock, target controls, BR/EDR idle page scanning and unsupported modes."""
import json
import os
import shutil
import struct
import subprocess
import sys
import time
from qemu_test import Machine, ROOT, write_bytes, read_bytes

OUTPUT = ROOT / 'artifacts/qemu' / ('bluetooth-tests-' + time.strftime('%Y%m%d-%H%M%S'))
DM, BLE = 0x4a000000, 0x4a000800
PERIOD = 0x10000000 * 625


def step(m, ns):
    if ns: m.command('clock_step %d' % ns)


def sample(m):
    m.write(DM + 0x100, 0x80000000)
    return m.read(DM + 0x100), m.read(DM + 0x104)


def target(m, index, ticks):
    ticks %= PERIOD
    m.write(DM + 0xe8 + index * 8, ticks // 625)
    m.write(DM + 0xec + index * 8, 624 - ticks % 625)


def irq(m):
    return m.command('readb 0xe00210e0') & 1


def functional(hart):
    m = Machine(OUTPUT / ('hart%d' % hart), hart=hart, budget_ns=10**18)
    try:
        m.write(DM + 0x4a4, 0x3fff3fff); assert m.read(DM + 0x4a4) == 0x3fff3fff
        assert sample(m) == (0, 624)
        for phase in (0, 1, 337, 499):
            m.qmp_command('system_reset'); step(m, phase)
            for i in range(3): target(m, i, 10 + i)
            m.write(DM + 0x18, 0xe0)
            step(m, 4999 - phase)
            assert m.read(DM + 0x1c) == 0 and not irq(m)
            for i in range(3):
                step(m, 1 if i == 0 else 500)
                assert m.read(DM + 0x1c) == 0x20 << i and irq(m)
                m.write(DM + 0x20, 0x20 << i); assert not irq(m)
            step(m, 10000); assert m.read(DM + 0x1c) == 0
        # Sample latch does not move until requested, including after DM reset.
        m.qmp_command('system_reset'); step(m, 625 * 500 - 1)
        assert sample(m) == (0, 0)
        step(m, 1); assert m.read(DM + 0x100) == 0 and m.read(DM + 0x104) == 0
        assert sample(m) == (1, 624)
        m.write(DM, 0x80000000); assert sample(m) == (1, 624)
        # Software IRQ, masked pending, independent W1C and FIFO still empty.
        m.write(DM, 0x08000000)
        assert m.read(DM + 0x1c) == 8 and not irq(m)
        m.write(DM + 0x18, 8); assert irq(m)
        m.write(DM + 0x20, 0x8000); assert irq(m) and m.read(DM + 0x24) == 0
        m.write(DM + 0x18, 0); assert not irq(m) and m.read(DM + 0x1c) == 8
        m.write(DM + 0x20, 8); assert m.read(DM + 0x1c) == 0
        # Overdue/equal target fires on the next global half-us tick.
        for delta in (-10, 0):
            m.qmp_command('system_reset'); step(m, 100 * 500 + 137)
            target(m, 0, 100 + delta)
            step(m, 362); assert m.read(DM + 0x1c) == 0
            step(m, 1); assert m.read(DM + 0x1c) == 0x20
        # Modulo-28-bit half-slots; crossing wrap must retain the forward delay.
        m.qmp_command('system_reset'); step(m, (PERIOD - 10) * 500 + 337)
        assert sample(m) == (0xfffffff, 9)
        target(m, 2, 4); step(m, 14 * 500 - 338)
        assert m.read(DM + 0x1c) == 0
        step(m, 1); assert m.read(DM + 0x1c) == 0x80 and sample(m) == (0, 620)
        # Half-slot write cancels; fine write replaces and starts the target.
        m.qmp_command('system_reset'); target(m, 1, 10)
        m.write(DM + 0xf0, 0); step(m, 6000); assert m.read(DM + 0x1c) == 0
        target(m, 1, 50); target(m, 1, 20)
        step(m, 3999); assert m.read(DM + 0x1c) == 0
        step(m, 1); assert m.read(DM + 0x1c) == 0x40
        m.write(BLE, 0x300)
        for off in (0xc, 0x28, 0x78, 0x80, 0x130, 0x17c):
            m.write(BLE + off, 0x12345678); assert m.read(BLE + off) == 0x12345678
        # BLE-local reset leaves DM time and its IRQ; DM reset leaves BLE config.
        m.write(BLE, 0x80000000); assert m.read(BLE + 0x28) == 0
        assert m.read(DM + 0x1c) == 0x40
        m.write(BLE, 0x300); m.write(DM, 0x80000000)
        assert m.read(BLE) == 0x300 and m.read(DM + 0x1c) == 0
        now = sample(m); step(m, 500); assert sample(m) != now
        for system in (False, True):
            now = sample(m); ticks = now[0] * 625 + 624 - now[1]
            target(m, 0, ticks + 10); m.write(DM + 0x18, 0xffffffff)
            if system: m.qmp_command('system_reset')
            else: m.write(DM, 0x80000000)
            step(m, 10000)
            assert m.read(DM + 0x1c) == 0 and not irq(m)
        assert m.read(BLE) == m.read(DM + 0x4a4) == 0
        print('Hart %d: Bluetooth clock/latch/3 targets, -1 ns, wrap, software IRQ, masks and reset isolation: PASS' % hart)
    finally:
        m.close()


def rejection():
    sequences = [
        ['writel 0x4a0004a4 0x4000'], ['writel 0x4a000400 0x400000'], ['readb 0x4a000100'], ['readl 0x4a000001'], ['readl 0x4a000200'],
        ['writel 0x4a000000 1'], ['writel 0x4a00002c 1'], ['writel 0x4a000030 1'],
        ['writel 0x4a000100 0x10000000'], ['writel 0x4a0000e8 0x10000000'],
        ['writel 0x4a0000ec 625'], ['writel 0x4a000800 0x04000000'],
        ['writel 0x4a000800 0x300', 'writel 0x4a000110 0x80000000'],
        ['writel 0x4a000860 1'], ['readl 0x4a000818'],
    ]
    for i, sequence in enumerate(sequences):
        m = Machine(OUTPUT / ('reject%d' % i))
        try:
            try:
                for command in sequence: m.command(command)
            except EOFError: pass
            else: raise AssertionError('Unsupported Bluetooth operation accepted: ' + str(sequence))
            assert m.process.wait(timeout=5) == 1
        finally:
            m.close()
    print('Bluetooth activity/crypto/clock updates/deep sleep, ranges and widths rejected: PASS')


def classic_page_scan():
    em, cs, classic = 0x200c0000, 0x200c2904, DM + 0x400
    for hart in (0, 1):
        m = Machine(OUTPUT / ('classic%d' % hart), hart=hart, budget_ns=10**9)
        try:
            def prepare(bandwidth=0x2bf2, window=0x8012, mode=5):
                m.qmp_command('system_reset')
                write_bytes(m, em, struct.pack('<8H', 0x4001, 0, 0, 604,
                                               (cs-em)//4, bandwidth, 0x1400, 0x0b00))
                state = bytearray(96)
                struct.pack_into('<H', state, 0, 0x8640 | mode)
                struct.pack_into('<H', state, 0x18, window)
                write_bytes(m, cs, state)
                m.write(classic, 0x100)
                m.write(DM+0x18, 0x8000)
                m.write(DM+0x110, 0x80000000)

            for bandwidth, window, duration in ((0x2bf2, 0x8012, 11250000),
                                                (0x8002, 0x8012, 625000),
                                                (0x2bf2, 0x8001, 625000)):
                prepare(bandwidth, window)
                assert m.command('readw %d' % em) == 0x4009
                step(m, 9999)
                assert m.command('readw %d' % em) == 0x4009 and not irq(m)
                step(m, 1)
                assert m.command('readw %d' % em) == 0x4011
                before = read_bytes(m, cs, 96)
                step(m, duration-1)
                assert m.command('readw %d' % em) == 0x4011 and not irq(m)
                step(m, 1)
                assert m.command('readw %d' % em) == 0x4019 and irq(m)
                assert read_bytes(m, cs, 96) == before[:94] + b'\x04\x00'
                assert m.read(DM+0x24) == 2  # END only, no fabricated RX/TX.
                m.write(DM+0x18, 0)
                assert not irq(m) and m.read(DM+0x1c) == 0x8000
                m.write(DM+0x20, 0x8000)
                assert m.read(DM+0x24) == 0
            for active in (False, True):
                prepare()
                if active: step(m, 10000)
                m.write(DM, 0xd0000000)
                step(m, 20000000)
                assert not irq(m) and m.read(DM+0x24) == 0
                assert sample(m)[0] * 625 + 624 - sample(m)[1] == 40000
            prepare()
            step(m, 10000)
            m.write(classic, 0x800100)
            assert m.read(classic) == 0x100 and m.read(DM+0x24) == 2
            assert m.command('readw %d' % (cs+0x5e)) == 0
            m.write(DM+0x20, 0x8000)
            step(m, 20000000)
            assert m.read(DM+0x24) == 0 and not irq(m)
            # The supported paging/connected formats have dedicated packet
            # tests. An unknown CS format must still be rejected.
            prepare(mode=31)
            try: step(m, 10000)
            except EOFError: pass
            else: raise AssertionError('Unknown BR/EDR CS format accepted')
            assert m.process.wait(timeout=5) == 1
        finally:
            m.close()
    print('BR/EDR idle page scan: exact deadlines, empty RX, END, masks, reset and abort: PASS')


def cpu_probe():
    compiler = os.environ.get('CROSS_COMPILE', 'riscv64-unknown-elf-') + 'gcc'
    if not shutil.which(compiler): compiler = '/opt/homebrew/opt/arcs-toolchain/bin/riscv64-unknown-elf-gcc'
    source = OUTPUT / 'bluetooth.S'
    source.write_text('#define ebreak li t6, 0xf0000000; sw a0, 0(t6); 9: j 9b\n' +
                      (ROOT / 'tests/fixtures/qemu_bluetooth.S').read_text())
    elf = OUTPUT / 'bluetooth.elf'
    subprocess.run([compiler, '-march=rv32imac_zicsr', '-mabi=ilp32', '-nostdlib',
                    '-nostartfiles', '-Wl,--build-id=none', '-T', str(ROOT / 'tests/fixtures/smoke.ld'),
                    str(source), '-o', str(elf)], check=True, timeout=30)
    for hart in (0, 1):
        out = OUTPUT / ('cpu%d' % hart)
        subprocess.run([sys.executable, str(ROOT / 'tools/qemu_run.py'), '--probe-elf', str(elf),
                        '--boot-hart', str(hart), '--virtual-ns', '10000000', '--output', str(out)],
                       check=True, timeout=90, stdout=subprocess.DEVNULL)
        r = json.loads((out / 'report.json').read_text())
        assert r['status'] == 'probe-pass' and r['cores'][hart]['interrupts'] == 17
        assert r['cores'][hart]['gpr'][2] == 0x20001000
        assert not any(c['exceptions'] for c in r['cores'])
        assert 5312500 <= r['virtual_ns'] < 5315000
    print('DM target WFI wake and 17 real ECLIC56 handlers on each hart: PASS')


if __name__ == '__main__':
    functional(0)
    functional(1)
    classic_page_scan()
    rejection()
    cpu_probe()
