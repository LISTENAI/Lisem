"""Assemble, sign and optionally notarize a relocatable macOS bundle."""
import argparse
import base64
import binascii
import hashlib
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time

from build_qemu import chip_rom_manifests
from version import product_version
from sdk_package import bundle_sdk

ROOT = Path(__file__).resolve().parents[1]
SYSTEM_PREFIXES = ('/System/Library/', '/usr/lib/')
QEMU_ENTITLEMENTS = {'com.apple.security.cs.allow-jit': True}
AUDIO_ENTITLEMENTS = {'com.apple.security.device.audio-input': True}
CAMERA_ENTITLEMENTS = {'com.apple.security.device.camera': True}
MEDIA_ENTITLEMENTS = {
    'com.apple.security.device.audio-input': True,
    'com.apple.security.device.camera': True,
}
SIGNING_DIR_NAME = 'lisem-macos-signing'
KEYCHAIN_FILENAME = 'lisem-signing.keychain-db'
NOTARY_KEY_FILENAME = 'lisem-notary-key.p8'
IDENTITY_RE = re.compile(r'^\s*\d+\)\s+([0-9A-Fa-f]{40})\s+"([^"]+)"', re.M)


def signing_config(identity=None, keychain=None, env=None):
    source = os.environ if env is None else env
    resolved_identity = (identity if identity is not None
                         else source.get('LISEM_MACOS_SIGN_IDENTITY', '')).strip() or '-'
    resolved_keychain = (keychain if keychain is not None
                         else source.get('LISEM_MACOS_KEYCHAIN', '')).strip() or None
    if resolved_identity == '-':
        resolved_keychain = None
    return resolved_identity, resolved_keychain


def codesign_command(path, *, identity='-', keychain=None, is_dylib=False,
                     identifier=None, entitlements_path=None, preserve_identifier=False):
    command = ['codesign', '--force', '--sign', identity]
    if identity != '-':
        if keychain:
            command += ['--keychain', str(keychain)]
        command.append('--timestamp')
        if not is_dylib:
            command += ['--options', 'runtime']
    if identifier:
        command += ['--identifier', identifier]
    elif preserve_identifier:
        command.append('--preserve-metadata=identifier')
    if entitlements_path is not None:
        command += ['--entitlements', str(entitlements_path)]
    command.append(str(path))
    return command


def verify_codesign_display(output_text, *, name, require_runtime):
    if 'Signature=adhoc' in output_text:
        raise RuntimeError(f'Ad-hoc signature found on {name}')
    if not re.search(r'^Authority=Developer ID Application:', output_text, re.M):
        raise RuntimeError(f'Developer ID Application authority missing on {name}')
    if not re.search(r'^Timestamp=(?!none\b)\S', output_text, re.M):
        raise RuntimeError(f'Secure timestamp missing on {name}')
    if require_runtime and not re.search(
            r'^CodeDirectory\b.*\bflags=0x[0-9a-fA-F]+\([^)]*\bruntime\b',
            output_text, re.M):
        raise RuntimeError(f'Hardened Runtime flag missing on {name}')


def verify_signed_binary(path, *, developer_id, require_runtime, expected_entitlements=None):
    if developer_id:
        display = subprocess.run(
            ['codesign', '--display', '--verbose=4', str(path)],
            capture_output=True, text=True, check=True, timeout=30)
        verify_codesign_display(display.stderr + '\n' + display.stdout,
                                name=path.name, require_runtime=require_runtime)
    if expected_entitlements:
        result = subprocess.run(
            ['codesign', '--display', '--entitlements', '-', '--xml', str(path)],
            capture_output=True, check=True, timeout=30)
        actual = plistlib.loads(result.stdout) if result.stdout.strip() else {}
        for key, expected in expected_entitlements.items():
            if actual.get(key) != expected:
                raise RuntimeError(f'Missing expected entitlement {key} on {path.name}')


def write_entitlements(directory, name, entitlements):
    path = directory / (name + '.entitlements.plist')
    path.write_bytes(plistlib.dumps(entitlements))
    return path


def decode_base64_secret(value, name):
    compact = ''.join(value.split())
    if not compact:
        raise RuntimeError(f'Secret {name} is empty')
    try:
        decoded = base64.b64decode(compact, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise RuntimeError(f'Secret {name} is not valid base64') from exc
    if not decoded:
        raise RuntimeError(f'Secret {name} decoded to empty bytes')
    return decoded


def decode_api_key_p8(value):
    stripped = value.strip()
    if stripped.startswith('-----BEGIN '):
        data = (stripped + '\n').encode('utf-8')
    else:
        data = decode_base64_secret(value, 'APPLE_API_KEY_P8_BASE64')
    if b'-----BEGIN PRIVATE KEY-----' not in data or b'-----END PRIVATE KEY-----' not in data:
        raise RuntimeError('APPLE_API_KEY_P8_BASE64 does not contain a PEM private key')
    return data


def resolve_signing_identity(find_identity_output, requested=None):
    identities = IDENTITY_RE.findall(find_identity_output)
    if requested:
        matches = [(sha1.upper(), name) for sha1, name in identities
                   if requested.lower() == sha1.lower() or requested == name]
        if not matches:
            raise RuntimeError('Configured MACOS_SIGN_IDENTITY was not found in the imported certificate')
        if len(matches) > 1:
            raise RuntimeError('Configured MACOS_SIGN_IDENTITY matched multiple certificates')
        sha1, name = matches[0]
        if not name.startswith('Developer ID Application:'):
            raise RuntimeError('Configured MACOS_SIGN_IDENTITY is not a Developer ID Application certificate')
        return sha1
    matches = [(sha1.upper(), name) for sha1, name in identities
               if name.startswith('Developer ID Application:')]
    if not matches:
        raise RuntimeError('No valid Developer ID Application identity found in the imported certificate')
    if len(matches) > 1:
        raise RuntimeError('Multiple Developer ID Application identities found; set MACOS_SIGN_IDENTITY')
    return matches[0][0]


def resolve_ci_signing_plan(mode, env):
    if mode not in ('adhoc', 'sign', 'notarize'):
        raise ValueError(f'Unsupported macOS signing mode: {mode}')
    if mode == 'adhoc':
        return {'mode': 'adhoc', 'sign': False, 'notarize': False}
    cert = env.get('MACOS_CERT_P12_BASE64', '').strip()
    password = env.get('MACOS_CERT_PASSWORD', '')
    identity = env.get('MACOS_SIGN_IDENTITY', '').strip()
    api_key = env.get('APPLE_API_KEY_P8_BASE64', '').strip()
    api_key_id = env.get('APPLE_API_KEY_ID', '').strip()
    api_issuer = env.get('APPLE_API_ISSUER_ID', '').strip()
    if mode == 'sign':
        if not cert:
            if password or identity:
                raise RuntimeError(
                    'Incomplete macOS signing configuration: MACOS_CERT_P12_BASE64 is missing')
            return {'mode': 'adhoc', 'sign': False, 'notarize': False, 'fallback': True}
        if not password:
            raise RuntimeError(
                'Incomplete macOS signing configuration: MACOS_CERT_PASSWORD is missing')
        return {'mode': 'sign', 'sign': True, 'notarize': False,
                'cert_base64': cert, 'cert_password': password, 'identity': identity or None}
    missing = [name for name, value in (
        ('MACOS_CERT_P12_BASE64', cert),
        ('MACOS_CERT_PASSWORD', password),
        ('APPLE_API_KEY_P8_BASE64', api_key),
        ('APPLE_API_KEY_ID', api_key_id),
        ('APPLE_API_ISSUER_ID', api_issuer),
    ) if not value]
    if missing:
        raise RuntimeError(
            'Missing required macOS release signing/notarization secrets: ' + ', '.join(missing))
    return {'mode': 'notarize', 'sign': True, 'notarize': True,
            'cert_base64': cert, 'cert_password': password, 'identity': identity or None,
            'api_key_base64': api_key, 'api_key_id': api_key_id, 'api_issuer': api_issuer}


def write_private_file(path, data):
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(descriptor, data)
    finally:
        os.close(descriptor)


def append_github_env(values, env_file):
    lines = []
    for key, value in values.items():
        if '\n' in value or '\r' in value:
            raise RuntimeError(f'Unexpected newline in environment value for {key}')
        lines.append(f'{key}={value}\n')
    with Path(env_file).open('a', encoding='utf-8') as stream:
        stream.writelines(lines)


def prepare_ci_signing(mode, env=None):
    source = os.environ if env is None else env
    plan = resolve_ci_signing_plan(mode, source)
    if not plan['sign']:
        if plan.get('fallback'):
            print('::warning::MACOS_CERT_P12_BASE64 is not configured; falling back to ad-hoc macOS signing.',
                  flush=True)
        return plan
    runner_temp = source.get('RUNNER_TEMP')
    if not runner_temp:
        raise RuntimeError('RUNNER_TEMP must be set for CI macOS signing')
    github_env = source.get('GITHUB_ENV')
    if not github_env:
        raise RuntimeError('GITHUB_ENV must be set for CI macOS signing')
    signing_dir = Path(runner_temp) / SIGNING_DIR_NAME
    if signing_dir.exists():
        shutil.rmtree(signing_dir)
    signing_dir.mkdir(mode=0o700, parents=True)
    os.chmod(signing_dir, 0o700)
    keychain = signing_dir / KEYCHAIN_FILENAME
    p12_path = signing_dir / 'certificate.p12'
    keychain_password = secrets.token_hex(24)
    write_private_file(p12_path, decode_base64_secret(plan['cert_base64'], 'MACOS_CERT_P12_BASE64'))
    try:
        subprocess.run(['security', 'create-keychain', '-p', keychain_password, str(keychain)],
                       check=True, timeout=30)
        subprocess.run(['security', 'set-keychain-settings', '-lut', '21600', str(keychain)],
                       check=True, timeout=30)
        subprocess.run(['security', 'unlock-keychain', '-p', keychain_password, str(keychain)],
                       check=True, timeout=30)
        subprocess.run(['security', 'import', str(p12_path), '-P', plan['cert_password'],
                        '-A', '-t', 'cert', '-f', 'pkcs12', '-k', str(keychain)],
                       check=True, timeout=30)
        subprocess.run(['security', 'set-key-partition-list',
                        '-S', 'apple-tool:,apple:,codesign:', '-s',
                        '-k', keychain_password, str(keychain)],
                       check=True, timeout=30)
    finally:
        p12_path.unlink(missing_ok=True)
    existing = [line.strip().strip('"')
                for line in output('security', 'list-keychains', '-d', 'user').splitlines()
                if line.strip()]
    search_list = [str(keychain)] + [item for item in existing if item != str(keychain)]
    subprocess.run(['security', 'list-keychains', '-d', 'user', '-s', *search_list],
                   check=True, timeout=30)
    identities = output('security', 'find-identity', '-v', '-p', 'codesigning', str(keychain))
    sha1 = resolve_signing_identity(identities, plan['identity'])
    exported = {
        'LISEM_MACOS_SIGN_IDENTITY': sha1,
        'LISEM_MACOS_KEYCHAIN': str(keychain),
    }
    if plan['notarize']:
        key_path = signing_dir / NOTARY_KEY_FILENAME
        write_private_file(key_path, decode_api_key_p8(plan['api_key_base64']))
        exported.update({
            'LISEM_MACOS_NOTARIZE': '1',
            'LISEM_MACOS_NOTARY_KEY_PATH': str(key_path),
            'LISEM_MACOS_NOTARY_KEY_ID': plan['api_key_id'],
            'LISEM_MACOS_NOTARY_ISSUER_ID': plan['api_issuer'],
        })
    append_github_env(exported, github_env)
    print(f'Configured macOS CI signing (mode={plan["mode"]}, identity={sha1})', flush=True)
    return {'mode': plan['mode'], 'identity': sha1}


def cleanup_ci_signing(env=None):
    source = os.environ if env is None else env
    runner_temp = source.get('RUNNER_TEMP')
    keychain = source.get('LISEM_MACOS_KEYCHAIN')
    if not keychain and runner_temp:
        candidate = Path(runner_temp) / SIGNING_DIR_NAME / KEYCHAIN_FILENAME
        if candidate.exists():
            keychain = str(candidate)
    if keychain:
        subprocess.run(['security', 'delete-keychain', keychain],
                       check=False, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=30)
    if runner_temp:
        shutil.rmtree(Path(runner_temp) / SIGNING_DIR_NAME, ignore_errors=True)


def run_with_retry(command, *, attempts=5, delay=15, timeout=120, label='command'):
    last = None
    for attempt in range(1, attempts + 1):
        result = subprocess.run(command, capture_output=True, text=True, timeout=timeout)
        if result.returncode == 0:
            return result
        last = result
        if attempt < attempts:
            print(f'{label} attempt {attempt}/{attempts} failed (exit {result.returncode}); '
                  f'retrying in {delay}s', flush=True)
            time.sleep(delay)
    detail = (last.stderr or last.stdout or '').strip() if last else ''
    raise RuntimeError(f'{label} failed after {attempts} attempts: {detail}')


def format_notary_issues(log_text):
    try:
        payload = json.loads(log_text)
    except ValueError:
        return log_text.strip()[:2000]
    summary = {
        'status': payload.get('status'),
        'statusSummary': payload.get('statusSummary'),
        'issues': [
            {k: issue.get(k) for k in ('severity', 'path', 'message', 'architecture') if k in issue}
            for issue in (payload.get('issues') or [])[:20]
        ],
    }
    return json.dumps(summary, indent=2)


def notarize_bundle(bundle, *, key_path, key_id, issuer_id, retry_attempts=5, retry_delay=15):
    bundle = Path(bundle)
    if not bundle.is_dir() or bundle.suffix != '.app':
        raise RuntimeError(f'Expected macOS .app bundle for notarization: {bundle}')
    with tempfile.TemporaryDirectory(prefix='.lisem-notarize-', dir=bundle.parent) as temporary:
        submission = Path(temporary) / (bundle.stem + '.zip')
        subprocess.run(['ditto', '-c', '-k', '--keepParent', str(bundle), str(submission)],
                       check=True, timeout=300)
        result = subprocess.run(
            ['xcrun', 'notarytool', 'submit', str(submission),
             '--key', str(key_path), '--key-id', key_id, '--issuer', issuer_id,
             '--wait', '--timeout', '25m', '--output-format', 'json'],
            capture_output=True, text=True, timeout=1800)
    try:
        payload = json.loads(result.stdout) if result.stdout.strip() else {}
    except ValueError:
        payload = {}
    submission_id = payload.get('id')
    status = payload.get('status')
    if result.returncode != 0 or status != 'Accepted':
        details = ''
        if submission_id:
            log = subprocess.run(
                ['xcrun', 'notarytool', 'log', str(submission_id),
                 '--key', str(key_path), '--key-id', key_id, '--issuer', issuer_id],
                capture_output=True, text=True, timeout=120)
            if log.returncode == 0 and log.stdout.strip():
                details = '\n' + format_notary_issues(log.stdout)
        stderr = (result.stderr or '').strip()
        raise RuntimeError(
            f'Apple notarization failed (status={status!r}, id={submission_id!r}, '
            f'exit={result.returncode}): {stderr}{details}')
    run_with_retry(['xcrun', 'stapler', 'staple', str(bundle)],
                   attempts=retry_attempts, delay=retry_delay, timeout=120, label='stapler staple')
    subprocess.run(['xcrun', 'stapler', 'validate', str(bundle)], check=True, timeout=60)
    subprocess.run(['codesign', '--verify', '--deep', '--strict', '--verbose=2', str(bundle)],
                   check=True, timeout=60)
    run_with_retry(['spctl', '--assess', '--type', 'execute', '--verbose=4', str(bundle)],
                   attempts=retry_attempts, delay=retry_delay, timeout=60, label='spctl assess')
    print(f'Notarized and stapled {bundle.name} (id={submission_id})', flush=True)
    return {'submission_id': submission_id, 'status': status}


def output(*command):
    return subprocess.check_output(command, text=True, timeout=30)


def dependencies(path):
    return [line.strip().split(' (compatibility version', 1)[0]
            for line in output('otool', '-L', str(path)).splitlines()[1:]]


def rpaths(path):
    lines = output('otool', '-l', str(path)).splitlines()
    return [lines[i + 2].strip().split('path ', 1)[1].split(' (offset', 1)[0]
            for i, line in enumerate(lines) if line.strip() == 'cmd LC_RPATH']


def minimum_system(path):
    lines = output('otool', '-l', str(path)).splitlines()
    versions = []
    command = None
    for line in lines:
        fields = line.strip().split()
        if len(fields) != 2:
            continue
        if fields[0] == 'cmd':
            command = fields[1]
        elif ((command == 'LC_BUILD_VERSION' and fields[0] == 'minos')
              or (command == 'LC_VERSION_MIN_MACOSX' and fields[0] == 'version')):
            versions.append(fields[1])
    if not versions:
        raise RuntimeError(f'Minimum macOS version missing: {path.name}')
    return max(tuple(map(int, version.split('.'))) for version in versions)


def copy_licenses(origin, destination):
    prefix = origin.parent.parent
    names = ('COPYING*', 'LICENSE*', 'LICENCE*', '*GPL*.txt', 'Copyright*')
    paths = {p for pattern in names for p in prefix.glob(pattern) if p.is_file()}
    if not paths:
        raise RuntimeError(f'Library license missing: {origin.name}')
    destination.mkdir(parents=True, exist_ok=True)
    for path in paths:
        shutil.copy2(path, destination / path.name)


def bundle_libraries(contents, binaries):
    frameworks = contents / 'Frameworks'
    frameworks.mkdir()
    pending = list(binaries)
    copied = {}
    while pending:
        source, target = pending.pop()
        paths = rpaths(source)
        identifiers = output('otool', '-D', str(source)).splitlines()[1:]
        for dependency in dependencies(source):
            if dependency in identifiers or dependency.startswith(SYSTEM_PREFIXES):
                continue
            if dependency.startswith('@loader_path/'):
                origin = source.parent / dependency.removeprefix('@loader_path/')
            elif dependency.startswith('@rpath/'):
                candidates = [Path(p.replace('@loader_path', str(source.parent))) /
                              dependency.removeprefix('@rpath/') for p in paths]
                origin = next((p for p in candidates if p.is_file()), None)
                if origin is None:
                    raise RuntimeError(f'Unresolved library {dependency} in {source.name}')
            else:
                origin = Path(dependency)
            origin = origin.resolve(strict=True)
            if origin == source.resolve():  # LC_ID_DYLIB, not an imported library.
                continue
            destination = frameworks / origin.name
            if destination.name in copied and copied[destination.name] != origin:
                raise RuntimeError(f'Conflicting library name: {origin.name}')
            if destination.name not in copied:
                copied[destination.name] = origin
                shutil.copy2(origin, destination)
                destination.chmod(0o755)
                copy_licenses(origin, contents / 'Resources/LICENSES' / origin.stem)
                pending.append((origin, destination))
            relative = os.path.relpath(destination, target.parent)
            subprocess.run(['install_name_tool', '-change', dependency,
                            '@loader_path/' + relative, str(target)], check=True, timeout=30)
        if target.suffix == '.dylib':
            subprocess.run(['install_name_tool', '-id', '@rpath/' + target.name, str(target)],
                           check=True, timeout=30)
        for path in paths:
            subprocess.run(['install_name_tool', '-delete_rpath', path, str(target)],
                           check=True, timeout=30)
    return list(frameworks.iterdir())


def package(bundle, target, *, sign_identity=None, keychain=None):
    identity, resolved_keychain = signing_config(sign_identity, keychain)
    developer_id = identity != '-'
    bundle.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix='.lisem-package-', dir=bundle.parent) as temporary:
        staged = Path(temporary) / 'Lisem.app'
        entitlements_dir = Path(temporary) / 'entitlements'
        entitlements_dir.mkdir()
        contents = staged / 'Contents'
        macos = contents / 'MacOS'
        resources = contents / 'Resources'
        runtime = resources / 'runtime'
        macos.mkdir(parents=True)
        (runtime / 'bin').mkdir(parents=True)
        (runtime / 'lib').mkdir()
        copies = [
            (target / 'lisem-desktop', macos / 'lisem-desktop'),
            (target / 'lisem', macos / 'lisem'),
            (ROOT / '.tools/qemu-build/qemu-system-riscv32', runtime / 'bin/qemu-system-riscv32'),
            (ROOT / '.tools/audio/lisa-audio', runtime / 'bin/lisa-audio'),
            (ROOT / '.tools/camera/lisa-camera', runtime / 'bin/lisa-camera'),
            (ROOT / '.tools/network/libarcs_slirp.dylib', runtime / 'lib/libarcs_slirp.dylib'),
        ]
        for source, destination in copies:
            shutil.copy2(source, destination)
            destination.chmod(0o755)
        for directory in ('boards', 'chips'):
            shutil.copytree(ROOT / directory, runtime / directory)
        bundle_sdk(runtime, target / 'lisem', '../../../MacOS/lisem')
        shutil.copy2(ROOT / 'desktop/assets/app/lisem.icns', resources / 'Lisem.icns')
        shutil.copytree(ROOT / 'LICENSES', resources / 'LICENSES')
        shutil.copy2(ROOT / 'LICENSE', resources / 'LICENSES' / 'Lisem.txt')
        for name in ('COPYING', 'COPYING.LIB'):
            shutil.copy2(ROOT / 'qemu' / name, resources / 'LICENSES' / ('QEMU-' + name))
        for name in ('COPYRIGHT', 'LICENSE'):
            shutil.copy2(ROOT / '.tools/network-source' / name,
                         resources / 'LICENSES' / ('Libslirp-' + name))
        # QEMU embeds the fixed ROM; its identification manifest is inspectable.
        (runtime / 'chip-roms.json').write_text(
            json.dumps(chip_rom_manifests(), indent=2) + '\n')
        libraries = bundle_libraries(contents, copies)
        executables = [path for _, path in copies] + libraries
        for path in executables:
            subprocess.run(['strip', '-S', str(path)], check=True, timeout=60)

        def sign_item(path, *, is_dylib=False, identifier=None,
                      entitlements=None, preserve_identifier=False, timeout=60):
            entitlements_path = (write_entitlements(entitlements_dir, path.name, entitlements)
                                 if entitlements else None)
            command = codesign_command(
                path, identity=identity, keychain=resolved_keychain, is_dylib=is_dylib,
                identifier=identifier, entitlements_path=entitlements_path,
                preserve_identifier=preserve_identifier)
            if developer_id:
                run_with_retry(command, attempts=3, delay=5, timeout=timeout,
                               label=f'codesign {path.name}')
            else:
                subprocess.run(command, check=True, timeout=timeout)

        dylibs = sorted(libraries) + [runtime / 'lib/libarcs_slirp.dylib']
        for path in sorted(libraries):
            sign_item(path, is_dylib=True, preserve_identifier=True)
        sign_item(runtime / 'lib/libarcs_slirp.dylib', is_dylib=True,
                  identifier='com.listenai.emulator.slirp')
        nested_executables = [
            (runtime / 'bin/qemu-system-riscv32', 'com.listenai.emulator.qemu', QEMU_ENTITLEMENTS),
            (runtime / 'bin/lisa-audio', 'com.listenai.emulator.audio', AUDIO_ENTITLEMENTS),
            (runtime / 'bin/lisa-camera', 'com.listenai.emulator.camera', CAMERA_ENTITLEMENTS),
            (macos / 'lisem', 'com.listenai.emulator.cli', MEDIA_ENTITLEMENTS),
        ]
        for path, identifier, entitlements in nested_executables:
            sign_item(path, is_dylib=False, identifier=identifier, entitlements=entitlements)
        files = {str(p.relative_to(runtime)): hashlib.sha256(p.read_bytes()).hexdigest()
                 for p in sorted(runtime.rglob('*')) if p.is_file()}
        frameworks = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(libraries)}
        (runtime / 'manifest.json').write_text(json.dumps(
            {'version': 1, 'files': files, 'frameworks': frameworks}, indent=2) + '\n')
        minimum = '.'.join(map(str, max((15, 0), *(minimum_system(p) for p in executables))))
        (contents / 'Info.plist').write_bytes(plistlib.dumps({
            'CFBundleIdentifier': 'com.listenai.emulator', 'CFBundleName': 'Lisem',
            'CFBundleDisplayName': 'Lisem', 'CFBundleExecutable': 'lisem-desktop',
            'CFBundlePackageType': 'APPL', 'CFBundleShortVersionString': product_version(),
            'CFBundleVersion': product_version(), 'NSHighResolutionCapable': True,
            'CFBundleIconFile': 'Lisem.icns',
            'LSMinimumSystemVersion': minimum,
            'NSMicrophoneUsageDescription': '将麦克风声音输入模拟设备。',
            'NSCameraUsageDescription': '将摄像头画面输入模拟设备。',
            'NSCameraUseContinuityCameraDeviceType': True}))
        sign_item(staged, is_dylib=False, entitlements=MEDIA_ENTITLEMENTS, timeout=120)
        subprocess.run(['codesign', '--verify', '--deep', '--strict', '--verbose=2', str(staged)],
                       check=True, timeout=60)
        for path in dylibs:
            verify_signed_binary(path, developer_id=developer_id, require_runtime=False)
        for path, _, entitlements in nested_executables:
            verify_signed_binary(path, developer_id=developer_id, require_runtime=True,
                                 expected_entitlements=entitlements)
        verify_signed_binary(staged, developer_id=developer_id, require_runtime=True,
                             expected_entitlements=MEDIA_ENTITLEMENTS)
        # Reject leaked build paths, including panic locations and install names.
        forbidden = [os.fsencode(ROOT), os.fsencode(Path.home())]
        for path in staged.rglob('*'):
            if path.is_file() and any(token in path.read_bytes() for token in forbidden):
                raise RuntimeError(f'Build path embedded in {path.relative_to(staged)}')
        for path in executables:
            for dependency in dependencies(path):
                if dependency.startswith(SYSTEM_PREFIXES):
                    continue
                if dependency in output('otool', '-D', str(path)).splitlines()[1:]:
                    continue
                if not dependency.startswith('@loader_path/'):
                    raise RuntimeError(f'External dependency in {path.name}: {dependency}')
                resolved = (path.parent / dependency.removeprefix('@loader_path/')).resolve(strict=True)
                if not resolved.is_relative_to(contents.resolve()):
                    raise RuntimeError(f'Library escapes application bundle: {path.name}')
        # Replace directory entries so mapped executables of a running app stay intact.
        previous = Path(temporary) / 'previous.app'
        if bundle.exists():
            bundle.rename(previous)
        try:
            staged.rename(bundle)
        except BaseException:
            if previous.exists():
                previous.rename(bundle)
            raise
    return bundle


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--prepare-ci-signing', choices=('adhoc', 'sign', 'notarize'),
                       help='Configure an ephemeral macOS signing keychain for CI')
    group.add_argument('--cleanup-ci-signing', action='store_true',
                       help='Delete the ephemeral macOS signing keychain and key files')
    group.add_argument('--notarize', type=Path,
                       help='Submit, staple and verify a signed macOS .app bundle')
    args = parser.parse_args()
    if args.prepare_ci_signing:
        prepare_ci_signing(args.prepare_ci_signing)
        return
    if args.cleanup_ci_signing:
        cleanup_ci_signing()
        return
    key_path = os.environ.get('LISEM_MACOS_NOTARY_KEY_PATH', '').strip()
    key_id = os.environ.get('LISEM_MACOS_NOTARY_KEY_ID', '').strip()
    issuer_id = os.environ.get('LISEM_MACOS_NOTARY_ISSUER_ID', '').strip()
    missing = [name for name, value in (
        ('LISEM_MACOS_NOTARY_KEY_PATH', key_path),
        ('LISEM_MACOS_NOTARY_KEY_ID', key_id),
        ('LISEM_MACOS_NOTARY_ISSUER_ID', issuer_id),
    ) if not value]
    if missing:
        parser.error('Missing notarization environment variables: ' + ', '.join(missing))
    notarize_bundle(args.notarize, key_path=Path(key_path), key_id=key_id, issuer_id=issuer_id)


if __name__ == '__main__':
    main()
