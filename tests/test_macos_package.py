"""macOS bundle metadata, signing command, CI secret and notarization checks."""
import base64
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'tools'))
import package_macos


@unittest.skipUnless(sys.platform == 'darwin', 'Requires the macOS SDK')
class MinimumSystem(unittest.TestCase):
    def test_legacy_and_current_macho(self):
        with tempfile.TemporaryDirectory() as directory:
            for version in ('10.13', '15.0'):
                with self.subTest(version=version):
                    library = Path(directory) / (version + '.dylib')
                    subprocess.run(
                        ['cc', '-dynamiclib', '-arch', 'x86_64',
                         '-mmacosx-version-min=' + version, '-x', 'c', '-', '-o', str(library)],
                        input=b'int probe(void) { return 1; }\n', check=True, timeout=30,
                    )
                    self.assertEqual(package_macos.minimum_system(library), tuple(map(int, version.split('.'))))


class MacosSigning(unittest.TestCase):
    def test_codesign_command_adhoc_vs_developer_id(self):
        path = Path('/tmp/Lisem.app/Contents/Resources/runtime/bin/qemu-system-riscv32')
        entitlements = Path('/tmp/qemu.entitlements.plist')
        adhoc = package_macos.codesign_command(
            path, identity='-', keychain='/tmp/ignored.keychain-db', is_dylib=False,
            identifier='com.listenai.emulator.qemu', entitlements_path=entitlements)
        self.assertEqual(adhoc, [
            'codesign', '--force', '--sign', '-',
            '--identifier', 'com.listenai.emulator.qemu',
            '--entitlements', str(entitlements), str(path),
        ])
        signed = package_macos.codesign_command(
            path, identity='A' * 40, keychain='/tmp/signing.keychain-db', is_dylib=False,
            identifier='com.listenai.emulator.qemu', entitlements_path=entitlements)
        self.assertEqual(signed, [
            'codesign', '--force', '--sign', 'A' * 40,
            '--keychain', '/tmp/signing.keychain-db', '--timestamp', '--options', 'runtime',
            '--identifier', 'com.listenai.emulator.qemu',
            '--entitlements', str(entitlements), str(path),
        ])
        dylib = Path('/tmp/Lisem.app/Contents/Frameworks/libglib-2.0.0.dylib')
        dylib_cmd = package_macos.codesign_command(
            dylib, identity='A' * 40, keychain='/tmp/signing.keychain-db',
            is_dylib=True, preserve_identifier=True)
        self.assertEqual(dylib_cmd, [
            'codesign', '--force', '--sign', 'A' * 40,
            '--keychain', '/tmp/signing.keychain-db', '--timestamp',
            '--preserve-metadata=identifier', str(dylib),
        ])
        self.assertNotIn('--options', dylib_cmd)
        self.assertNotIn('--deep', signed)

    def test_resolve_signing_identity(self):
        sha1 = '0123456789abcdef0123456789abcdef01234567'
        other = 'fedcba9876543210fedcba9876543210fedcba98'
        listing = (
            f'  1) {sha1} "Developer ID Application: ListenAI (TEAM123456)"\n'
            f'  2) {other} "Apple Development: Dev (TEAM123456)"\n'
            '     2 valid identities found\n'
        )
        self.assertEqual(package_macos.resolve_signing_identity(listing), sha1.upper())
        self.assertEqual(
            package_macos.resolve_signing_identity(listing, 'Developer ID Application: ListenAI (TEAM123456)'),
            sha1.upper())
        self.assertEqual(package_macos.resolve_signing_identity(listing, sha1), sha1.upper())
        with self.assertRaisesRegex(RuntimeError, 'not a Developer ID Application'):
            package_macos.resolve_signing_identity(listing, other)
        with self.assertRaisesRegex(RuntimeError, 'not found'):
            package_macos.resolve_signing_identity(listing, 'Developer ID Application: Missing')
        duplicate = (
            f'  1) {sha1} "Developer ID Application: First (TEAM1)"\n'
            f'  2) {other} "Developer ID Application: Second (TEAM2)"\n'
        )
        with self.assertRaisesRegex(RuntimeError, 'Multiple Developer ID Application'):
            package_macos.resolve_signing_identity(duplicate)

    def test_resolve_ci_signing_plan(self):
        self.assertEqual(package_macos.resolve_ci_signing_plan('adhoc', {}),
                         {'mode': 'adhoc', 'sign': False, 'notarize': False})
        fallback = package_macos.resolve_ci_signing_plan('sign', {})
        self.assertEqual(fallback, {'mode': 'adhoc', 'sign': False, 'notarize': False, 'fallback': True})
        with self.assertRaisesRegex(RuntimeError, 'MACOS_CERT_PASSWORD'):
            package_macos.resolve_ci_signing_plan('sign', {'MACOS_CERT_P12_BASE64': 'Zm9v'})
        with self.assertRaisesRegex(RuntimeError, 'MACOS_CERT_P12_BASE64'):
            package_macos.resolve_ci_signing_plan('sign', {'MACOS_CERT_PASSWORD': 'secret'})
        staging = package_macos.resolve_ci_signing_plan('sign', {
            'MACOS_CERT_P12_BASE64': 'Zm9v',
            'MACOS_CERT_PASSWORD': 'secret',
            'APPLE_API_KEY_P8_BASE64': 'unused',
        })
        self.assertTrue(staging['sign'])
        self.assertFalse(staging['notarize'])
        with self.assertRaisesRegex(RuntimeError, 'APPLE_API_KEY_P8_BASE64'):
            package_macos.resolve_ci_signing_plan('notarize', {
                'MACOS_CERT_P12_BASE64': 'Zm9v',
                'MACOS_CERT_PASSWORD': 'secret',
            })
        prod = package_macos.resolve_ci_signing_plan('notarize', {
            'MACOS_CERT_P12_BASE64': 'Zm9v',
            'MACOS_CERT_PASSWORD': 'secret',
            'APPLE_API_KEY_P8_BASE64': 'YmFy',
            'APPLE_API_KEY_ID': 'KEY1234567',
            'APPLE_API_ISSUER_ID': '00000000-0000-0000-0000-000000000000',
        })
        self.assertTrue(prod['sign'])
        self.assertTrue(prod['notarize'])

    def test_secret_decoders(self):
        self.assertEqual(package_macos.decode_base64_secret('Zm9v\nYmFy\n', 'TEST'), b'foobar')
        with self.assertRaisesRegex(RuntimeError, 'not valid base64'):
            package_macos.decode_base64_secret('not!base64', 'TEST')
        pem = '-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----\n'
        encoded = base64.b64encode(pem.encode()).decode()
        self.assertEqual(package_macos.decode_api_key_p8(encoded), pem.encode())
        self.assertEqual(package_macos.decode_api_key_p8(pem), pem.encode())
        with self.assertRaisesRegex(RuntimeError, 'PEM private key'):
            package_macos.decode_api_key_p8(base64.b64encode(b'not-a-key').decode())

    def test_verify_codesign_display(self):
        valid = (
            'Executable=/tmp/Lisem.app/Contents/MacOS/lisem-desktop\n'
            'CodeDirectory v=20500 size=100 flags=0x10000(runtime) hashes=10+2 location=embedded\n'
            'Authority=Developer ID Application: ListenAI (TEAM123456)\n'
            'Timestamp=Dec 2, 2026 at 18:00:00\n'
        )
        package_macos.verify_codesign_display(valid, name='Lisem.app', require_runtime=True)
        for bad, pattern in (
            (valid.replace('Authority=Developer ID Application: ListenAI (TEAM123456)', 'Signature=adhoc'), 'Ad-hoc'),
            (valid.replace('Timestamp=Dec 2, 2026 at 18:00:00', 'Timestamp=none'), 'Secure timestamp'),
            (valid.replace('flags=0x10000(runtime)', 'flags=0x0(none)'), 'Hardened Runtime'),
        ):
            with self.subTest(pattern=pattern), self.assertRaisesRegex(RuntimeError, pattern):
                package_macos.verify_codesign_display(bad, name='Lisem.app', require_runtime=True)
        dylib_display = valid.replace('flags=0x10000(runtime)', 'flags=0x0(none)')
        package_macos.verify_codesign_display(dylib_display, name='libarcs_slirp.dylib', require_runtime=False)

    def test_notarize_bundle_accepted_and_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            bundle = Path(directory) / 'Lisem.app'
            bundle.mkdir()
            calls = []

            def fake_run(command, **kwargs):
                calls.append(command)
                if command[:3] == ['xcrun', 'notarytool', 'submit']:
                    return subprocess.CompletedProcess(
                        command, 0, stdout=json.dumps({'id': 'sub-1', 'status': 'Accepted'}), stderr='')
                if command[:3] == ['xcrun', 'stapler', 'staple'] and calls.count(command) == 1:
                    return subprocess.CompletedProcess(command, 65, stdout='', stderr='propagation delay')
                return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

            with patch.object(package_macos.subprocess, 'run', side_effect=fake_run), \
                 patch.object(package_macos.time, 'sleep'):
                result = package_macos.notarize_bundle(
                    bundle, key_path=Path(directory) / 'key.p8',
                    key_id='KEY1234567', issuer_id='issuer-1', retry_attempts=2, retry_delay=0)
            self.assertEqual(result, {'submission_id': 'sub-1', 'status': 'Accepted'})
            self.assertTrue(any(cmd[:3] == ['xcrun', 'stapler', 'validate'] for cmd in calls))
            self.assertTrue(any(cmd[:3] == ['spctl', '--assess', '--type'] for cmd in calls))

            def fake_reject(command, **kwargs):
                if command[:3] == ['xcrun', 'notarytool', 'submit']:
                    return subprocess.CompletedProcess(
                        command, 0, stdout=json.dumps({'id': 'sub-2', 'status': 'Invalid'}), stderr='')
                if command[:3] == ['xcrun', 'notarytool', 'log']:
                    return subprocess.CompletedProcess(
                        command, 0, stdout=json.dumps({
                            'status': 'Invalid',
                            'statusSummary': 'Archive contains critical validation errors',
                            'issues': [{'severity': 'error', 'path': 'Lisem.app/Contents/MacOS/lisem',
                                        'message': 'The signature does not include a secure timestamp.'}],
                        }), stderr='')
                return subprocess.CompletedProcess(command, 0, stdout='', stderr='')

            with patch.object(package_macos.subprocess, 'run', side_effect=fake_reject), \
                 self.assertRaisesRegex(RuntimeError, 'secure timestamp'):
                package_macos.notarize_bundle(
                    bundle, key_path=Path(directory) / 'key.p8',
                    key_id='KEY1234567', issuer_id='issuer-1')


if __name__ == '__main__':
    unittest.main()
