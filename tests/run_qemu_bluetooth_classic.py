#!/usr/bin/env python3
"""BR/EDR radio, cipher and HFP regressions through native model boundaries."""
import json
import struct
import subprocess
import sys
import time
from qemu_test import Machine, ROOT, write_bytes, read_bytes
from run_qemu_bluetooth import DM, irq
from run_qemu_bluetooth_activity import word, rword, step

OUTPUT = ROOT / 'artifacts/qemu' / ('bluetooth-classic-' + time.strftime('%Y%m%d-%H%M%S'))
EM, CS, RX, BUFFER = 0x200c0000, 0x200c1000, 0x200c2000, 0x200c3000
ADDRESS = bytes.fromhex('112233445566')
FHS = bytes(range(18))


def native_units():
    sys.path.insert(0, str(ROOT / 'tools'))
    from build_qemu import BUILD, current_build
    if not current_build():
        raise SystemExit('Build the current QEMU sources before running classic Bluetooth tests')
    targets = ['test-listenai-br', 'test-listenai-cvsd',
               'test-listenai-hfp', 'test-listenai-hfp-audio', 'test-listenai-br-peer',
               'test-listenai-avdtp', 'test-listenai-a2dp', 'test-listenai-avrcp']
    subprocess.run(['ninja', '-C', str(BUILD), '-j', '8'] +
                   ['tests/unit/' + name for name in targets], check=True, timeout=300)
    for name in targets:
        subprocess.run([str(BUILD / 'tests/unit' / name)], check=True, timeout=180)


def get(m, name):
    return m.qmp_command('qom-get', {'path': '/machine', 'property': name})


def setup(m, mode=5, bandwidth=0x2bf2, synchronous=False, cvsd=False, reset=True):
    if reset:
        m.qmp_command('system_reset')
    else:
        m.write(DM+0x400, 0x800100)
        m.write(DM+0x20, 0x8000)
    write_bytes(m, EM, struct.pack('<8H', 0x40c1 if synchronous else 0x4001, 0, 0, 604, (CS-EM)//4, bandwidth, 0, 0))
    state = bytearray(96)
    struct.pack_into('<H', state, 0, 0x8640 | mode)
    struct.pack_into('<H', state, 6, 3 | (0x100 if mode == 3 else 0))
    state[8:14] = ADDRESS
    struct.pack_into('<H', state, 0x18, 0x8012)
    struct.pack_into('<H', state, 0x56, 0x8123)
    write_bytes(m, CS, state)
    for index in range(2):
        descriptor = RX + index * 16
        write_bytes(m, descriptor, b'\xa5\x5a' * 8)
        word(m, descriptor, (RX-EM+(1-index)*16)//4)
        word(m, descriptor+12, BUFFER-EM+index*32)
    write_bytes(m, BUFFER, b'\xcc'*64)
    m.write(DM+0x428, (RX-EM)//4)
    m.write(DM+0x400, 0x100)
    m.write(DM+0x490, 68<<8)
    m.write(DM+0x18, 0x8000)
    if synchronous:
        m.write(DM+0x610, 0x6506 if cvsd else 0xe506)
        if cvsd:
            m.write(DM+0x670, 0x310080)
        m.write(DM+0x618, 0x3800//4)
        m.write(DM+0x61c, 0x3900//4)
        m.write(DM+0x620, 0x1000a)
        m.write(DM+0x624, (30<<20)|(7<<16)|(30<<4)|7)
        m.write(DM+0x40c, 0x2000)
    m.write(DM+0x110, 0x80000000)
    step(m, 10000)
    assert rword(m, CS+0x56)==0x123  # No stale FRRXOK from a preceding event.
    if mode != 5: return
    # Access-code ID exchange precedes FHS; ID never consumes an RX descriptor.
    before = read_bytes(m, RX, 32)
    trace_before = get(m, 'br-tx')
    assert not receive(m)
    assert receive(m, payload=b'', header=0x400)
    step(m, 1250*500-1)
    assert get(m, 'br-tx') == trace_before and read_bytes(m, RX, 32) == before
    step(m, 1)
    assert json.loads(get(m, 'br-tx').splitlines()[-1])['header'] == 0x400
    step(m, 625*500)


def receive(m, payload=FHS, address=ADDRESS, header=0x290, crc=True, ph=0, synchronous=None):
    at = int(get(m, 'ble-clock'))+1
    value = f'{at},21,{int(crc)},{address.hex()},{header},{ph},{payload.hex()}'
    if synchronous:value+=',,'+synchronous
    m.qmp_command('qom-set', {'path': '/machine', 'property': 'br-rx', 'value': value})
    step(m, 500)
    return get(m, 'br-rx') == 'accepted'


def sink_radio(hart):
    for mode in (8, 4):
        m = Machine(OUTPUT/f'sink{hart}-{mode}', hart=hart, budget_ns=10**9)
        def peer(request):
            m.qmp_command('qom-set', {'path':'/machine','property':'x-lisem-br-peer',
                                     'value':json.dumps(request)})
            return json.loads(get(m, 'x-lisem-br-peer'))
        try:
            setup(m, mode)
            if mode == 8:
                write_bytes(m, CS+8, bytes.fromhex('338b9e000000'))
            else:
                desc, data = EM+0x3400, EM+0x3500
                word(m, CS+0x1a, (desc-EM)//4)
                write_bytes(m, desc, struct.pack('<6H',0,0x90,0,0,data-EM,0))
                fhs = bytearray(18)
                central = bytes.fromhex('ffeeddccbbaa')
                for bit in range(48):
                    dst = 34+bit if bit < 24 else 64+bit-24
                    fhs[dst//8] |= ((central[bit//8] >> (bit%8))&1) << (dst%8)
                fhs[14] = 1
                write_bytes(m, data, fhs)
            state = peer({'action':'listen','local_address':ADDRESS.hex()})
            step(m, 10_000_000)
            state = peer({'action':'status'})
            assert state['active'] and not state['error'], state
            if mode == 8:
                assert state['sent'] >= 1 and not state['paged'], state
                assert rword(m, RX)&0x8000  # Real FHS completed through DMA.
                fhs = read_bytes(m, BUFFER, 18)
                address = bytearray(6)
                for bit in range(48):
                    src = 34+bit if bit < 24 else 64+bit-24
                    address[bit//8] |= ((fhs[src//8] >> (src%8))&1) << (bit%8)
                assert address == ADDRESS
            else:
                assert state['paged'] and state['sent'] == 2, state
                assert irq(m) and rword(m, CS+0x5e)&0x2000
            peer({'action':'cancel','generation':state['generation']})
            before = get(m, 'br-tx')
            # Controller may keep sending inquiry; cancelled peer never responds.
            sent = peer({'action':'status'})['sent']
            step(m, 5_000_000)
            assert peer({'action':'status'})['sent'] == sent
        finally:
            m.close()
    print(f'Hart {hart}: sink inquiry/FHS discovery, paging and cancellation: PASS')


def multislot(hart):
    for kind, maximum, slots in ((10,121,3),(11,183,3),(14,224,5),(15,339,5)):
        m = Machine(OUTPUT/f'multislot{hart}-{kind}', hart=hart, budget_ns=10**9)
        try:
            setup(m, 2)
            origin = json.loads(get(m, 'br-tx').splitlines()[0])['half_microseconds']
            def until(at): step(m, (at-int(get(m, 'ble-clock')))*500)
            desc, data = EM+0x3400, EM+0x3500
            payload = bytes((i*37+9)&255 for i in range(maximum))
            word(m, CS+6, 0x103); word(m, CS+0x1a, (desc-EM)//4)
            write_bytes(m, desc, struct.pack('<6H',0,kind<<3,(maximum<<3)|6,data-EM,0,0))
            write_bytes(m, data, payload)
            until(origin+2500)
            tx = json.loads(get(m,'br-tx').splitlines()[-1])
            assert tx['payload'] == payload.hex() and (tx['header']>>3)&15 == kind
            frames = get(m,'br-tx')
            until(origin+2500+1250)
            assert not receive(m,b'',header=0x181)  # Still occupies its TX slots.
            until(origin+2500+slots*1250)
            assert get(m,'br-tx') == frames
            assert receive(m,b'',header=0x181)
            step(m,252*500)
            assert rword(m,desc)&0x8000
            until(origin+2500+(slots+1)*1250)
            assert len(get(m,'br-tx').splitlines()) == len(frames.splitlines())+1
            # Minimal reservation: long TX still owns the actual return slot.
            setup(m, 3, bandwidth=751)
            word(m, CS, (rword(m, CS)&~31)|2)
            word(m, CS+0x1a, (desc-EM)//4)
            write_bytes(m, desc, struct.pack('<6H',0,kind<<3,(maximum<<3)|6,data-EM,0,0))
            write_bytes(m, data, payload)
            # Start a fresh master activity with TX ready before its first slot.
            m.write(DM+0x400, 0x800100); m.write(DM+0x20, 0x8000)
            word(m, EM, 0x4001)
            m.write(DM+0x110, 0x80000000)
            step(m,10000)
            origin = json.loads(get(m,'br-tx').splitlines()[-1])['half_microseconds']
            until(origin+slots*1250)
            assert not irq(m) and not rword(m,desc)&0x8000
            assert receive(m,b'',header=0x181)
            step(m,252*500)
            assert irq(m) and rword(m,desc)&0x8000
            # Slave RX: real long payload and the response wait for all slots.
            setup(m,3)
            word(m,CS+0x12,maximum<<6)
            word(m,RX+10,BUFFER-EM)
            write_bytes(m,BUFFER,b'\xcc'*(maximum+2))
            assert receive(m,payload,header=(kind<<3)|1,ph=(maximum<<3)|6)
            bits=(maximum+4)*8
            duration=2*(126+(((bits+9)//10)*15 if kind in (10,14) else bits))
            step(m,(duration-1)*500)
            assert not rword(m,RX)&0x8000
            step(m,500)
            assert rword(m,RX)&0x8000 and read_bytes(m,BUFFER,maximum)==payload
            assert read_bytes(m,BUFFER+maximum,2)==b'\xcc'*2
        finally:m.close()
    print(f'Hart {hart}: DM3/DH3/DM5/DH5 payload bounds, slot ownership and DMA: PASS')


def master_link(hart):
    m = Machine(OUTPUT/f'master{hart}', hart=hart, budget_ns=10**9)
    def packets():
        return [json.loads(line) for line in get(m, 'br-tx').splitlines()]
    def until(at):
        step(m, (at-int(get(m, 'ble-clock')))*500)
    try:
        setup(m, 4)
        origin = packets()[0]['half_microseconds']
        desc, data = EM+0x3400, EM+0x3500
        word(m, CS+0x1a, (desc-EM)//4)
        write_bytes(m, desc, struct.pack('<6H', 0, 0x90, 0, 0, data-EM, 0))
        write_bytes(m, data, FHS)
        assert not receive(m, b'', header=0x400)  # Cannot receive during TX slot.
        until(origin+1250)
        assert receive(m, b'', header=0x400)
        step(m, 136*500)
        assert rword(m, CS)&31 == 6 and not irq(m)
        until(origin+2500)
        fhs = packets()[-1]
        assert fhs['header'] == 0x90 and fhs['half_microseconds'] == origin+2500
        assert not rword(m, RX)&0x8000  # IDs have no DMA payload.
        until(origin+3750)
        assert receive(m, b'', header=0x400)
        step(m, 136*500)
        assert irq(m) and rword(m, EM)&0x38 == 24
        assert rword(m, CS+0x56)&0x8000 and rword(m, CS+0x5e)&0x2000
        trace = packets()
        step(m, 5000000)
        assert packets() == trace
        # A master connection transmits POLL, admits a real slave response,
        # and only completes a pending descriptor after receiving its ACK.
        setup(m, 2)
        origin = packets()[0]['half_microseconds']
        assert (packets()[0]['header'] >> 3)&15 == 1
        word(m, CS+6, 0x103)
        word(m, CS+0x1a, (desc-EM)//4)
        write_bytes(m, desc, struct.pack('<6H', 0, 0x18, 23, 0, data-EM, 0))
        write_bytes(m, data, b'\x08\x19')
        until(origin+2500)
        assert packets()[-1]['payload'] == '0819'
        assert not rword(m, desc)&0x8000
        until(origin+3750)
        assert receive(m, b'', header=0x181)
        step(m, 252*500)
        assert rword(m, desc)&0x8000
        assert rword(m, CS+0x58) == 1
        # Abort pending paging: no FHS after cancellation, exactly one END.
        setup(m, 4)
        origin = packets()[0]['half_microseconds']
        until(origin+1250)
        assert receive(m, b'', header=0x400)
        step(m, 136*500)
        m.write(DM+0x400, 0x200100)
        trace = packets()
        step(m, 5000000)
        assert packets() == trace and m.read(DM+0x24) == 2
    finally:
        m.close()
    print(f'Hart {hart}: master ID/FHS paging, peer ACK, POLL/DMA ownership and abort: PASS')


def synchronous_cvsd(hart):
    m = Machine(OUTPUT/f'cvsd{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m, 3, synchronous=True, cvsd=True)
        m.write(DM+0x18, 0)
        write_bytes(m, EM+0x3800, b'\x00'*60 + b'\xcc'*4)
        write_bytes(m, EM+0x3900, b'\xcc'*64)
        assert receive(m, b'\xff'*30, header=(7<<3)|2, synchronous='esco')
        step(m, 764*500-1)
        assert read_bytes(m, EM+0x3900, 64) == b'\xcc'*64
        step(m, 1)
        converted = struct.unpack('<30h', read_bytes(m, EM+0x3900, 60))
        assert converted[-1] < -1000 and len(set(converted)) > 10
        assert read_bytes(m, EM+0x393c, 4) == b'\xcc'*4
        assert m.read(DM+0x614)&0x30000 == 0
        step(m, (1250-764)*500)
        packet = json.loads(get(m, 'br-tx').splitlines()[-1])
        assert bytes.fromhex(packet['payload']) == b'\xaa'*30
        assert read_bytes(m, EM+0x383c, 4) == b'\xcc'*4
        m.write(DM+0x610, 0)
        assert not irq(m)
    finally:
        m.close()
    print(f'Hart {hart}: CVSD PCM bank conversion, wire bytes and bounds: PASS')


def synchronous_audio(hart):
    m = Machine(OUTPUT/f'synchronous{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m,3,synchronous=True)
        m.write(DM+0x18,0)  # Observe the independent BR audio interrupt.
        incoming=bytes(range(30));outgoing=bytes(range(90,120))
        write_bytes(m,EM+0x3800,outgoing)
        write_bytes(m,EM+0x3900,b'\xcc'*64)
        # A channel configuration in an empty medium cannot invent audio.
        step(m,1000000)
        assert m.read(DM+0x610)==0xe506 and not irq(m)
        start=int(get(m,'ble-clock'))+1
        assert receive(m,incoming,header=(7<<3)|2,synchronous='esco')
        step(m,764*500-1)
        assert read_bytes(m,EM+0x3900,64)==b'\xcc'*64
        step(m,1)
        assert read_bytes(m,EM+0x3900,64)==incoming+b'\xcc'*34
        assert m.read(DM+0x614)&0x30000==0
        assert rword(m,CS+0x5a)==0x100 and rword(m,RX+6)==0
        step(m,(1250-764)*500)
        packet=json.loads(get(m,'br-tx').splitlines()[-1])
        assert packet['synchronous']==2 and packet['rate']==0
        assert packet['payload']==outgoing.hex() and packet['payload_header']==0
        assert packet['header']&0x100 and len(bytes.fromhex(packet['wire']))==32
        # IRQ at INTDELAY (5 slots), TOG at the next 6-slot interval.
        now=int(get(m,'ble-clock'))
        step(m,(start+6250-now)*500-1)
        assert not irq(m) and m.read(DM+0x610)==0xe506
        step(m,1)
        assert irq(m) and m.read(DM+0x410)==0x2000 and m.read(DM+0x610)==0xe506
        m.write(DM+0x40c,0);assert not irq(m)
        assert m.read(DM+0x410)==0x2000
        m.write(DM+0x414,0x2000);m.write(DM+0x40c,0x2000)
        assert not irq(m)
        step(m,1250*500)
        assert m.read(DM+0x610)==0x8000e506 and not irq(m)
        assert m.read(DM+0x614)&0xc0000==0x80000
        # Disabling cancels the free-running clock, retaining no stale DMA.
        m.write(DM+0x610,0)
        before=read_bytes(m,EM+0x3900,64)
        step(m,10000000)
        assert not irq(m) and m.read(DM+0x610)==0
        assert read_bytes(m,EM+0x3900,64)==before
        # Bad data remains invalid; a valid retry supplies the real payload.
        setup(m,3,synchronous=True)
        write_bytes(m,EM+0x3900,b'\xcc'*64)
        assert receive(m,incoming,header=(7<<3)|2,synchronous='esco',crc=False)
        step(m,764*500)
        assert read_bytes(m,EM+0x3900,64)==b'\xcc'*64
        assert m.read(DM+0x614)&0x30000==0x10000
        step(m,1250*500)
        assert receive(m,incoming,header=(7<<3)|2,synchronous='esco')
        step(m,764*500)
        assert read_bytes(m,EM+0x3900,30)==incoming
        m.write(DM,0xd0000000)
        before=read_bytes(m,EM,0x8000)
        step(m,10000000)
        assert read_bytes(m,EM,0x8000)==before and not irq(m)
    finally:m.close()
    print(f'Hart {hart}: eSCO payload, invalid/retry, audio IRQ before bank switch and cancellation: PASS')


def synchronous_retired_descriptor(hart):
    m = Machine(OUTPUT/f'iso-retired{hart}', hart=hart, budget_ns=10**9)
    try:
        for enabled in (False, True):
            for window in (0, 0x8012):
                m.qmp_command('system_reset')
                write_bytes(m, CS, bytes(96))
                word(m, CS, 5)
                word(m, CS+0x18, window)
                # Future ISO entry, with a CS already retired by the guest.
                now = int(get(m, 'ble-clock'))
                target = (now//625+50)*625+20
                write_bytes(m, EM, struct.pack('<8H', 0x90c1,
                    target//625 & 0xffff, target//625 >> 16, 604,
                    (CS-EM)//4, 0x703, 0, 0))
                m.write(DM+0x400, 0x100)
                m.write(DM+0x18, 0x8000)
                m.write(DM+0x610, 0xe50c if enabled else 0)
                m.write(DM+0x110, 0x80000000)
                step(m, (target-int(get(m, 'ble-clock'))-1)*500)
                assert rword(m, EM)&0x38 == 8 and not irq(m)
                step(m, 500)
                assert rword(m, EM)&0x38 == 16
                duration = (window & 0x1fff)*1250 if window else 1
                step(m, duration*500)
                assert rword(m, EM)&0x38 == 24 and irq(m)
                assert m.read(DM+0x24) == 2
                assert m.read(DM+0x24) == 2  # Ownership survives observation.
                assert not get(m, 'br-tx')
                m.write(DM+0x20, 0x8000)
                assert not irq(m)
                step(m, 10000000)
                assert not irq(m)
    finally:
        m.close()
    print(f'Hart {hart}: retired ISO descriptor window, END FIFO and ownership: PASS')


def link_enable(hart):
    m = Machine(OUTPUT/f'link-enable{hart}', hart=hart, budget_ns=10**9)
    try:
        # LSBTEN does not reset DM or return ownership before END/ACK.
        # The hardware oracle is an empty page window with ATT_NB=1.
        for queued in (False, True):
            setup(m, 3)
            if queued:
                m.qmp_command('system_reset')
                setup(m, 3)
                m.write(DM+0x400, 0x800100)
                m.write(DM+0x20, 0x8000)
                word(m, EM, 0x4001)
                now = int(get(m, 'ble-clock'))
                target = now//625+16
                word(m, EM+2, target)
                word(m, EM+6, 624)
                m.write(DM+0x110, 0x80000000)
            else:
                assert receive(m, b'\x08\x19', header=0x99, ph=23)
                step(m, 10000)
            before = read_bytes(m, RX, 32)
            clock = int(get(m, 'ble-clock'))
            m.write(DM+0x400, 0)
            assert not irq(m) and m.read(DM+0x24) == 0
            assert rword(m, EM)&0x38 == (8 if queued else 16)
            assert not receive(m, b'\x08\x19', header=0x99, ph=23)
            step(m, 1000000)
            assert read_bytes(m, RX, 32) == before
            assert not get(m, 'br-tx') and not irq(m)
            # The configured empty window still expires and posts one END.
            step(m, 30000000)
            assert rword(m, EM)&0x38 == 24
            assert m.read(DM+0x24) == 2 and irq(m)
            assert int(get(m, 'ble-clock')) > clock
            m.write(DM+0x400, 0x100)
            assert irq(m) and m.read(DM+0x24) == 2
            m.write(DM+0x20, 0x8000)
            step(m, 1000000)
            assert not irq(m) and read_bytes(m, RX, 32) == before
        setup(m, 3)
        # Abort a received packet before its response. Delivered RX stays;
        # re-enable must not send a stale response or acknowledge a TX DMA.
        assert receive(m, b'\x08\x19', header=0x99, ph=23)
        step(m, 372*500)
        before = read_bytes(m, RX, 32)
        m.write(DM+0x400, 0)
        step(m, 1000000)
        m.write(DM+0x400, 0x100)
        step(m, 1000000)
        assert not get(m, 'br-tx') and read_bytes(m, RX, 32) == before
        assert receive(m, b'\x08\x19', header=0x299, ph=23)
        step(m, 1250*500)
        assert get(m, 'br-tx')
    finally:
        m.close()
    print(f'Hart {hart}: LSBTEN, retained DM ownership/END and interrupted radio transfers: PASS')


def inquiry(hart):
    m = Machine(OUTPUT/f'inquiry{hart}', hart=hart, budget_ns=10**9)
    iac = bytes.fromhex('338b9e000000')
    def start():
        m.qmp_command('system_reset')
        assert m.read(DM+0x530) == 0x01000100
        m.write(DM+0x530, 0x0100d001)
        assert m.read(DM+0x530) == 0x0100d001
        # LOAD has clocked completion; reads themselves cannot clear it.
        assert m.read(DM+0x530) == 0x0100d001
        step(m, 500)
        assert m.read(DM+0x530) == 0x0100c001
        m.qmp_command('system_reset')
        write_bytes(m, EM, struct.pack('<8H', 0x4001, 0, 0, 604,
                                      (CS-EM)//4, 10000, 0, 0))
        state = bytearray(96)
        struct.pack_into('<H', state, 0, 0x8048)
        struct.pack_into('<H', state, 6, 4)
        state[8:14] = iac
        struct.pack_into('<H', state, 0x26, 0x101)
        write_bytes(m, CS, state)
        write_bytes(m, RX, bytes(32))
        word(m, RX, (RX-EM+16)//4)
        word(m, RX+12, BUFFER-EM)
        word(m, RX+16, (RX-EM)//4)
        word(m, RX+28, BUFFER-EM+32)
        write_bytes(m, BUFFER, b'\xcc'*64)
        m.write(DM+0x428, (RX-EM)//4)
        m.write(DM+0x400, 0x100)
        m.write(DM+0x18, 0x8000)
        m.write(DM+0x110, 0x80000000)
        step(m, 10000)
    def packets():
        return [json.loads(line) for line in get(m, 'br-tx').splitlines()]
    try:
        start()
        assert len(packets()) == 1 and packets()[0]['header'] == 0x400
        assert not receive(m, address=iac)  # TX slot, not a receive window.
        now = int(get(m, 'ble-clock'))
        step(m, (20+1250-now)*500)
        assert [p['half_microseconds'] for p in packets()] == [20, 645]
        assert not receive(m, address=ADDRESS)
        assert receive(m, address=iac)
        step(m, 731*500)
        assert not rword(m, RX)&0x8000
        step(m, 500)
        assert rword(m, RX)&0x8000 and read_bytes(m, BUFFER, 18) == FHS
        assert rword(m, RX+2)>>11 == 4 and rword(m, RX+4) == 0x290
        assert rword(m, CS)&31 == 8  # FHS discovery is not a connection.
        step(m, 12000000)
        assert rword(m, EM)&0x38 == 24 and m.read(DM+0x24) == 2
        assert irq(m)
        m.write(DM+0x20, 0x8000)
        assert not irq(m)
        for reset in (False, True):
            start()
            step(m, 1300*500)
            assert receive(m, address=iac)
            before = read_bytes(m, RX, 32)
            if reset:
                m.write(DM, 0xd0000000)
            else:
                m.write(DM+0x400, 0x200100)
                assert m.read(DM+0x400) == 0x100
                assert m.read(DM+0x24) == 2 and irq(m)
            trace = packets()
            step(m, 12000000)
            assert packets() == trace and read_bytes(m, RX, 32) == before
            if reset: assert not irq(m)
        start()
        m.write(DM+0x400, 0)
        trace = packets()
        step(m, 2000000)
        m.write(DM+0x400, 0x100)
        step(m, 12000000)
        assert packets() == trace and not rword(m, RX)&0x8000
    finally:
        m.close()
    print(f'Hart {hart}: inquiry ID slots, FHS DMA, empty medium, abort/reset and gating: PASS')


def receive_timestamp(hart):
    m = Machine(OUTPUT/f'rx-clock{hart}', hart=hart, budget_ns=10**9)
    try:
        for delay in (0, 68, 81, 127):
            setup(m, 3)
            m.write(DM+0x490, delay<<8)
            now = int(get(m, 'ble-clock'))
            at = ((now//625)+1)*625-100
            if at <= now: at += 625
            step(m, (at-now-1)*500)
            assert receive(m, b'\x08\x19', header=0x99, ph=23)
            step(m, 372*500)
            capture = at+delay*2
            clock = rword(m,CS+0x52)|(rword(m,CS+0x54)<<16)
            fine = rword(m,CS+0x56)
            assert clock == capture//625 and fine == 0x8000|(624-capture%625)
            # Removing the programmed receiver latency recovers the same
            # packet start across a native half-slot boundary.
            assert clock*625+624-(fine&1023)-delay*2 == at
    finally:m.close()
    print(f'Hart {hart}: RX path latency and half-slot carry: PASS')


def synchronous_edr(hart):
    m = Machine(OUTPUT/f'esco-edr{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m, 3, synchronous=True)
        word(m,CS+6,rword(m,CS+6)|0x800)
        m.write(DM+0x620, 0x1003a)
        m.write(DM+0x624, (60<<20)|(6<<16)|(60<<4)|6)
        incoming=bytes(range(60));outgoing=bytes(range(60,120))
        write_bytes(m,EM+0x3800,outgoing)
        write_bytes(m,EM+0x3900,b'\xcc'*60)
        assert not receive(m,incoming,header=(6<<3)|2,synchronous='esco3')
        assert receive(m,incoming,header=(6<<3)|2,synchronous='esco2')
        # 126 us BR prefix + 5 us guard + 11 us sync + 248 us payload
        # + 2 us trailer for a 60-byte 2-EV3 packet and its CRC.
        step(m,784*500-1)
        assert read_bytes(m,EM+0x3900,60)==b'\xcc'*60
        step(m,1)
        assert read_bytes(m,EM+0x3900,60)==incoming
        step(m,(1250-784)*500)
        frame=json.loads(get(m,'br-tx').splitlines()[-1])
        assert frame['rate']==2 and frame['synchronous']==2
        assert frame['payload']==outgoing.hex() and len(bytes.fromhex(frame['wire']))==62
    finally:m.close()
    print(f'Hart {hart}: 2-EV3 packet duration, payload and rate rejection: PASS')


def run(hart):
    m=Machine(OUTPUT/f'hart{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m)
        before=read_bytes(m, RX, 32)
        for payload, address, header in ((FHS[:-1],ADDRESS,0x290), (FHS,ADDRESS[::-1],0x290),
                                         (b'',ADDRESS,0x88)):
            assert not receive(m,payload,address,header)
        assert read_bytes(m,RX,32)==before and not irq(m)
        start=int(get(m,'ble-clock'))+1
        assert receive(m)
        step(m,732*500-1)
        assert read_bytes(m,RX,32)==before and read_bytes(m,BUFFER,64)==b'\xcc'*64
        assert not irq(m)
        step(m,1)
        assert rword(m,RX)==((RX-EM+16)//4)|0x8000
        assert rword(m,RX+2)==3<<11 and rword(m,RX+4)==0x290
        assert rword(m,RX+6)==0 and rword(m,RX+8)==21<<8
        assert rword(m,RX+10)==0x5aa5 and rword(m,RX+12)==BUFFER-EM
        assert read_bytes(m,BUFFER,64)==FHS+b'\xcc'*46
        assert rword(m,CS)==0x47 and rword(m,CS+0x5e)==0x404
        assert rword(m,CS+0x5a)==1 and rword(m,CS+0x52)==(start+136)//625
        assert m.read(DM+0x428)==(RX-EM+16)//4 and not irq(m)
        step(m, (1250-732)*500)
        assert len(get(m,'br-tx').splitlines())==2 and not irq(m)
        step(m,136*500)
        assert irq(m) and m.read(DM+0x24)==2
        m.write(DM+0x20,0x8000);step(m,20000000)
        assert not irq(m) and m.read(DM+0x24)==0
        # CRC failures publish a failed descriptor but cannot establish a page response.
        setup(m);assert receive(m,crc=False);step(m,732*500)
        assert rword(m,RX+2)==(3<<11)|4 and rword(m,CS)==0x8645 and not irq(m)
        # Full/invalid rings leave guest memory and the current pointer unchanged.
        for fault in ('done','pointer','next','buffer'):
            setup(m)
            if fault=='done':word(m,RX,rword(m,RX)|0x8000)
            if fault=='pointer':m.write(DM+0x428,0x1ffd)
            if fault=='next':word(m,RX,0)
            if fault=='buffer':word(m,RX+12,0x7fff)
            before=read_bytes(m,EM,0x8000);pointer=m.read(DM+0x428)
            assert receive(m);step(m,732*500)
            assert read_bytes(m,EM,0x8000)==before and m.read(DM+0x428)==pointer and not irq(m)
            stats=json.loads(get(m,'br-rx-stats'))
            assert stats['received']==0 and stats['no_space' if fault=='done' else 'invalid']==1
        # Reset and scan abort cancel packet-end writes rather than publishing stale data.
        for reset in (False,True):
            setup(m);assert receive(m);step(m,100000)
            if reset:m.write(DM,0xd0000000)
            else:m.write(DM+0x400,0x800100);m.write(DM+0x20,0x8000)
            before=read_bytes(m,EM,0x8000)
            step(m,1000000)
            assert read_bytes(m,EM,0x8000)==before and not irq(m)
    finally:m.close()
    print(f'Hart {hart}: FHS packet-end publication, CRC, bounds, ownership, reset/abort: PASS')



def connected(hart):
    m = Machine(OUTPUT/f'acl{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m,3)
        tx=EM+0x2200
        word(m,CS+0x1a,(tx-EM)//4)
        write_bytes(m,tx,struct.pack('<6H',(tx-EM)//4,3<<3,2*8+3,0,0x3100,0))
        write_bytes(m,EM+0x3100,b'\x07\x33')
        assert receive(m,b'',header=0x89)
        step(m,1250*500)
        frames=[json.loads(x) for x in get(m,'br-tx').splitlines()]
        assert len(frames)==1 and frames[0]['payload']=='0733'
        assert not rword(m,tx)&0x8000
        first=frames[0]
        step(m,1000*500)
        # Lost ACK: same owned descriptor/sequence and payload must be retried.
        assert receive(m,b'',header=0x89)
        step(m,1250*500)
        second=json.loads(get(m,'br-tx').splitlines()[-1])
        assert second['header']==first['header'] and second['payload']==first['payload']
        assert not rword(m,tx)&0x8000
        step(m,1000*500)
        for i in range(2):word(m,RX+i*16,(RX-EM+(1-i)*16)//4)
        assert receive(m,b'\x08\x19',header=0x199,ph=2*8+3)
        step(m,1250*500)
        assert rword(m,tx)&0x8000 and rword(m,CS+0x58)==1
        assert read_bytes(m,BUFFER,2)==b'\x08\x19' and rword(m,RX+2)==3<<11
        assert json.loads(get(m,'br-tx').splitlines()[-1])['payload']==''
        step(m,500*500)
        assert receive(m,b'\x08\x19',header=0x199,ph=2*8+3)
        step(m,1250*500)
        assert rword(m,RX+16+2)==(3<<11)|0x10
        assert rword(m,CS+0x58)==1 # Duplicate ARQN cannot complete a new descriptor.
    finally:m.close()
    print(f'Hart {hart}: real TX payload, retransmission, ACK ownership and duplicate RX: PASS')


def ack_flow(hart):
    m = Machine(OUTPUT/f'flow{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m,3)
        tx=EM+0x2200
        word(m,CS+0x1a,(tx-EM)//4)
        write_bytes(m,tx,struct.pack('<6H',0,3<<3,2*8+2,0x3100,0,0))
        write_bytes(m,EM+0x3100,b'AB')
        # FLOW=0 blocks new ACL but still permits a NULL response.
        assert receive(m,b'',header=9)
        step(m,1250*500)
        frame=json.loads(get(m,'br-tx').splitlines()[-1])
        assert frame['payload']=='' and not rword(m,tx)&0x8000
        step(m,600*500)
        assert receive(m,b'',header=0x89)
        step(m,1250*500)
        frame=json.loads(get(m,'br-tx').splitlines()[-1])
        assert frame['payload']=='4142'
        # ACK is in the protected baseband header, independent of payload CRC.
        step(m,600*500)
        for i in range(2):word(m,RX+i*16,(RX-EM+(1-i)*16)//4)
        assert receive(m,b'XY',header=0x199,ph=23,crc=False)
        step(m,1250*500)
        assert rword(m,tx)&0x8000 and rword(m,RX+2)&4
        assert not json.loads(get(m,'br-tx').splitlines()[-1])['header']&0x100
        step(m,600*500)
        assert receive(m,b'XY',header=0x199,ph=23)
        step(m,1250*500)
        assert json.loads(get(m,'br-tx').splitlines()[-1])['header']&0x100
        # Lost ACK retries the same SEQN: ACK even if repeat's CRC is damaged.
        step(m,600*500)
        word(m,RX,(RX-EM+16)//4)
        assert receive(m,b'XY',header=0x199,ph=23,crc=False)
        step(m,1250*500)
        assert rword(m,RX+2)==(3<<11)|0x14
        assert json.loads(get(m,'br-tx').splitlines()[-1])['header']&0x100
    finally:m.close()
    print(f'Hart {hart}: ACL flow control, protected-header ACK and CRC retry/duplicate: PASS')


def reconnected(hart):
    m = Machine(OUTPUT/f'reconnect{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m, 3)
        assert receive(m, b'AB', header=0x199, ph=23)
        step(m, 1250*500)
        assert rword(m, RX+2) == 3<<11
        # A new page to the same central begins a new ARQ context even if
        # firmware reuses its CS memory and the first packet has SEQN=0.
        setup(m, reset=False)
        fhs = bytearray(18)
        for bit in range(48):
            target = 34+bit if bit < 24 else 64+bit-24
            fhs[target//8] |= ((ADDRESS[bit//8] >> (bit%8)) & 1) << (target%8)
        assert receive(m, fhs)
        step(m, (1250+136)*500)
        setup(m, 3, reset=False)
        assert receive(m, b'CD', header=0x199, ph=23)
        step(m, 1250*500)
        assert rword(m, RX+2) == 3<<11, 'New connection inherited duplicate filtering'
        assert read_bytes(m, BUFFER, 2) == b'CD'
    finally:
        m.close()
    print(f'Hart {hart}: new FHS clears old ACL ARQ with reused CS and address: PASS')


def slot_end(hart):
    m = Machine(OUTPUT/f'slot{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m, 3, bandwidth=700)
        tx = EM + 0x2200
        word(m, CS+0x1a, (tx-EM)//4)
        write_bytes(m, tx, struct.pack('<6H', 0, 3<<3, 2*8+3, 0, 0x3100, 0))
        write_bytes(m, EM+0x3100, b'\x07\x33')
        window = json.loads(get(m, 'br-window'))
        start = int(get(m, 'ble-clock'))+1
        assert receive(m, b'', header=0x89)
        step(m, (window['end']-int(get(m, 'ble-clock')))*500)
        # Budget expiration cannot truncate the admitted DM1 response.
        frames = [json.loads(x) for x in get(m, 'br-tx').splitlines()]
        assert len(frames)==1 and frames[0]['half_microseconds']==start+1250
        assert frames[0]['payload']=='0733' and not irq(m)
        finish = start+1250+372
        step(m, (finish-int(get(m, 'ble-clock')))*500-1)
        assert not irq(m) and not rword(m, tx)&0x8000
        step(m, 1)
        assert irq(m) and not rword(m, tx)&0x8000
        assert not receive(m, b'', header=0x189)
    finally:
        m.close()
    print(f'Hart {hart}: admitted TX completes before END, no post-budget RX: PASS')

def receive_budget(hart):
    m = Machine(OUTPUT/f'rx-budget{hart}', hart=hart, budget_ns=10**9)
    try:
        for cancel in (False, True):
            # A normal POLL/NULL-sized reservation can receive a longer DM1.
            setup(m, 2, bandwidth=751)
            tx = json.loads(get(m, 'br-tx').splitlines()[0])
            at = tx['half_microseconds'] + 1250
            step(m, (at - int(get(m, 'ble-clock'))) * 500)
            payload = bytes(range(9))
            assert receive(m, payload, header=0x198, ph=9*8+7)
            received_at = int(get(m, 'ble-clock'))
            step(m, 252*500)
            assert not irq(m) and not rword(m, RX)&0x8000
            if cancel:
                m.write(DM+0x400, 0x800100)
                m.write(DM+0x20, 0x8000)
            step(m, (received_at+552-int(get(m, 'ble-clock')))*500-1)
            assert not rword(m, RX)&0x8000
            step(m, 1)
            if cancel:
                assert not rword(m, RX)&0x8000 and not irq(m)
            else:
                assert irq(m) and rword(m, RX)&0x8000
                assert read_bytes(m, BUFFER, 9) == payload
                assert rword(m, RX+2) == 3<<11
                assert rword(m, RX+4) == 0x198
            assert not receive(m, payload, header=0x198, ph=9*8+7)
    finally:
        m.close()
    print(f'Hart {hart}: admitted RX completes before END, budget/abort cannot forge DMA: PASS')


def native_clock(hart):
    m = Machine(OUTPUT/f'clock{hart}', hart=hart, budget_ns=10**12)
    try:
        # Mini3 register probe: SRMSK 0..4 gives 1,2,4,8,16 half-slots;
        # 5..7 gives every half-slot. SRVAL compares the preceding count.
        for bits in range(8):
            for value in (0, 1, 5, 15):
                m.qmp_command('system_reset')
                period = 1 << (bits if bits <= 4 else 0)
                phase = (value + 1) % period
                control = (bits << 28) | (value << 24)
                m.write(DM+0x18, control | 1)
                m.write(DM+0x20, 1)
                edge = phase or period
                step(m, edge * 312500 - 1)
                assert not m.read(DM+0x1c) & 1 and not irq(m)
                step(m, 1)
                assert m.read(DM+0x1c) & 1 and irq(m)
                # Mask hides the status but retains the pending latch.
                m.write(DM+0x18, control)
                assert not m.read(DM+0x1c) & 1 and not irq(m)
                m.write(DM+0x18, control | 1)
                assert m.read(DM+0x1c) & 1 and irq(m)
                m.write(DM+0x20, 1)
                assert not irq(m)
                step(m, period * 312500 - 1)
                assert not irq(m)
                step(m, 1)
                assert irq(m)
                # ACK while masked clears the latch; it is not a timer reset.
                m.write(DM+0x18, control)
                m.write(DM+0x20, 1)
                m.write(DM+0x18, control | 1)
                assert not irq(m)
        # Reprogramming preserves the global clock phase and replaces only
        # this comparator. Target events and software IRQ are independent.
        m.qmp_command('system_reset')
        m.write(DM+0x18, 0x40000009)
        step(m, 312500)
        m.write(DM+0x20, 1)
        step(m, 12345)
        m.write(DM, 0x08000000)
        m.write(DM+0x18, 0x21000009)
        assert m.read(DM+0x1c)==8
        m.write(DM+0x20, 8)
        step(m, 312500-12346)
        assert not irq(m)
        step(m, 1)
        assert m.read(DM+0x1c)==1 and irq(m)
        m.write(DM, 0x80000000)
        assert not irq(m) and not m.read(DM+0x1c)
        step(m, 312500)
        assert not irq(m) and not m.read(DM+0x1c)
    finally:
        m.close()
    print(f'Hart {hart}: native half-slot comparator, phase, mask, W1C and reset: PASS')

def encrypted(hart):
    # Bluetooth Core Vol 2 G, 1.1 test 1, first 125 stream bits, LSB first.
    bits = ('0100011001101001010011100110000110010011001101000101110010000111'
            '0111000100011000100101001001001000011011101101111000110110100')
    stream = bytes(sum(int(bits[i+j]) << j for j in range(8))
                   for i in range(0, 120, 8))

    def crc(data):
        value = 0  # Standard vector's UAP is zero.
        for octet in data:
            for bit in range(8):
                value = (value >> 1) ^ (0x8408 if (value ^ (octet >> bit)) & 1 else 0)
        return value.to_bytes(2, 'little')

    def offset(m, at):
        value = (-(at // 625)) & 0xfffffff
        word(m, CS+2, value & 0xffff)
        word(m, CS+4, value >> 16)

    m = Machine(OUTPUT/f'cipher{hart}', hart=hart, budget_ns=10**9)
    try:
        setup(m, 3)
        write_bytes(m, CS+8, bytes(6))
        write_bytes(m, CS+0x2e, bytes(16))
        word(m, CS+0x16, 1)
        tx = EM+0x2200
        word(m, CS+0x1a, (tx-EM)//4)
        write_bytes(m, tx, struct.pack('<6H', 0, 3<<3, 2*8+3, 0, 0x3100, 0))
        write_bytes(m, EM+0x3100, b'\x07\x33')
        at = int(get(m, 'ble-clock'))+1
        offset(m, at+1250)
        assert receive(m, b'', address=bytes(6), header=0x89)
        step(m, 1250*500)
        frame = json.loads(get(m, 'br-tx').splitlines()[-1])
        clear = b'\x13\x07\x33'
        expected = bytes(a^b for a,b in zip(clear+crc(clear), stream))
        assert frame['wire']==expected.hex()
        assert frame['payload']=='0000' and frame['payload_header']==0
        assert not rword(m, tx)&0x8000  # Encryption never completes ownership.
        for fault in ('none', 'crc', 'key', 'clear'):
            setup(m, 3)
            write_bytes(m, CS+8, bytes(6))
            write_bytes(m, CS+0x2e, bytes([1 if fault=='key' else 0])+bytes(15))
            word(m, CS+0x16, 0x100)
            at = int(get(m, 'ble-clock'))+1
            offset(m, at)
            clear = b'\x17\x08\x19'
            wire = bytearray(a^b for a,b in zip(clear+crc(clear), stream))
            if fault=='crc':wire[-1]^=1
            value = (f'{at},21,1,000000000000,153,0,,{wire.hex()}' if fault!='clear'
                     else f'{at},21,1,000000000000,153,23,0819')
            m.qmp_command('qom-set', {'path':'/machine','property':'br-rx','value':value})
            before = read_bytes(m, RX, 16)
            step(m, 372*500)
            assert read_bytes(m, RX, 16)==before
            step(m, 500)
            assert rword(m, RX)&0x8000
            assert bool(rword(m, RX+2)&4)==(fault!='none')
            if fault=='none':assert read_bytes(m, BUFFER, 2)==b'\x08\x19'
            step(m, (1250-372)*500)
            response=json.loads(get(m,'br-tx').splitlines()[-1])
            assert bool(response['header']&0x100)==(fault=='none')
    finally:
        m.close()
    print(f'Hart {hart}: E0 standard stream, encrypted RX/TX, CRC/key/cleartext rejection: PASS')

if __name__=='__main__':
    native_units()
    sink_radio(0)
    sink_radio(1)
    multislot(0)
    multislot(1)
    master_link(0)
    master_link(1)
    inquiry(0)
    inquiry(1)
    native_clock(0)
    native_clock(1)
    run(0)
    run(1)
    connected(0)
    connected(1)
    slot_end(0)
    slot_end(1)
    receive_budget(0)
    receive_budget(1)

    encrypted(0)
    encrypted(1)

    ack_flow(0)
    ack_flow(1)
    reconnected(0)
    reconnected(1)
    synchronous_audio(0)
    synchronous_audio(1)

    synchronous_retired_descriptor(0)
    synchronous_retired_descriptor(1)
    link_enable(0)
    link_enable(1)
    receive_timestamp(0)
    receive_timestamp(1)
    synchronous_edr(0)
    synchronous_edr(1)
    synchronous_cvsd(0)
    synchronous_cvsd(1)
