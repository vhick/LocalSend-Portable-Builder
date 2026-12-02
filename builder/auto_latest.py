"""Auto-Latest integration; the original LocalSend builder remains unchanged."""
import argparse
import configparser
import hashlib
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import struct
import urllib.error
import urllib.parse
import urllib.request
import zipfile

UPSTREAM = 'localsend/localsend'
ROOT = 'LocalSendPortable'
APP_ID = 'LocalSendPortable-community'
ARCH = {'x64': 'x86-64', 'arm64': 'arm-64'}
ENGINES = {'custom-nsis', 'official'}
MARKER = '<!-- portable-release-publisher:managed:v2 -->'


def api(path, optional=False):
    headers = {'Accept': 'application/vnd.github+json', 'User-Agent': 'LocalSend-AutoLatest/1.0', 'X-GitHub-Api-Version': '2022-11-28'}
    if os.environ.get('GH_TOKEN'):
        headers['Authorization'] = 'Bearer ' + os.environ['GH_TOKEN']
    try:
        with urllib.request.urlopen(urllib.request.Request('https://api.github.com/' + path, headers=headers), timeout=45) as response:
            return json.load(response)
    except urllib.error.HTTPError as exc:
        if optional and exc.code == 404:
            return None
        raise


def version_number(value):
    value = value.removeprefix('v')
    if not re.fullmatch(r'(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})\.(?:0|[1-9][0-9]{0,4})', value) or any(int(x) > 65535 for x in value.split('.')):
        raise ValueError('Expected stable numeric X.Y.Z version (optional v prefix)')
    return value


def metadata(version, arch, engine, revision):
    version = version_number(version)
    if arch not in ARCH or engine not in ENGINES or not re.fullmatch(r'r[1-9][0-9]{0,5}', revision):
        raise ValueError('Invalid architecture, engine, or revision (use r1, r2, etc.)')
    return dict(version=version, architecture=arch, engine=engine, revision=revision,
                tag=f'portable-v{version}-localsend-{arch}-{engine}-{revision}',
                zip=f'LocalSend-{version}-{arch}-True-Portable.zip',
                paf=f'{ROOT}_{version}.0_{engine}-{revision}.paf.exe',
                title=f'LocalSend Portable v{version} ({arch}, {engine}, {revision})')


def resolve_asset(release, requested, arch):
    if release.get('draft') is not False or release.get('prerelease') is not False:
        raise ValueError('Upstream release is not a published stable release')
    tag = release['tag_name']
    version = version_number(tag)
    if tag != 'v' + version or (requested and version != version_number(requested)):
        raise ValueError('Unexpected upstream version/tag')
    name = f'LocalSend-{version}-windows-{ARCH[arch]}.zip'
    matches = [a for a in release['assets'] if a.get('name') == name]
    if len(matches) != 1:
        raise ValueError('Expected exactly one official Windows asset: ' + name)
    asset = matches[0]
    expected = f'https://github.com/{UPSTREAM}/releases/download/{tag}/{name}'
    digest = asset.get('digest') or ''
    if asset.get('browser_download_url') != expected or not re.fullmatch(r'sha256:[0-9a-fA-F]{64}', digest) or asset.get('size', 0) <= 0 or asset.get('state') != 'uploaded':
        raise ValueError('Official ZIP URL, state, size or SHA-256 is invalid')
    return version, digest[7:].lower()


def existing_release(record, m):
    if record is None:
        return False
    expected = {m['zip'], m['paf'], 'SHA256SUMS.txt'}
    assets = record.get('assets', [])
    if (record.get('draft') is not False or record.get('prerelease') is not False
            or record.get('tag_name') != m['tag'] or record.get('name') != m['title']
            or MARKER not in (record.get('body') or '') or len(assets) != 3
            or {a.get('name') for a in assets} != expected
            or any(a.get('size', 0) <= 0 or a.get('state') != 'uploaded' for a in assets)):
        raise ValueError('Existing release is incomplete or unexpected; inspect it and select a new revision. Never overwrite.')
    return True


def discover():
    requested = os.environ.get('INPUT_VERSION', '').strip()
    arch = os.environ.get('INPUT_ARCH', 'x64') or 'x64'
    engine = os.environ.get('INPUT_ENGINE', 'custom-nsis') or 'custom-nsis'
    revision = os.environ.get('INPUT_REVISION', 'r1') or 'r1'
    if arch not in ARCH:
        raise ValueError('Unsupported architecture')
    event = os.environ['GITHUB_EVENT_NAME']
    publish = os.environ.get('INPUT_PUBLISH', '').lower() == 'true'
    if event == 'schedule':
        if requested:
            raise ValueError('Scheduled builds must use latest stable')
    elif event != 'workflow_dispatch':
        raise ValueError('Unexpected event')
    endpoint = 'tags/v' + version_number(requested) if requested else 'latest'
    release = api(f'repos/{UPSTREAM}/releases/{endpoint}')
    version, digest = resolve_asset(release, requested, arch)
    m = metadata(version, arch, engine, revision)
    m['digest'] = digest
    repo = os.environ['GITHUB_REPOSITORY']
    if not re.fullmatch(r'[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+', repo):
        raise ValueError('Invalid caller repository')
    tag = urllib.parse.quote(m['tag'], safe='')
    if not publish:
        build = event == 'workflow_dispatch'
        reason = 'Manual dry-run (no release or downloadable artifacts)' if build else 'Scheduled discovery only; automatic publishing not enabled'
    else:
        old = api(f'repos/{repo}/releases/tags/{tag}', optional=True)
        if existing_release(old, m):
            build, reason = False, 'Matching published release metadata/assets already exist (not a fresh content verification)'
        else:
            if api(f'repos/{repo}/git/ref/tags/{tag}', optional=True) is not None:
                raise ValueError('A Git tag already exists without a matching release; use a new revision')
            build, reason = True, 'New release; proceed to packaging'
    m.update(build=str(build).lower(), publish=str(publish).lower())
    with open(os.environ['GITHUB_OUTPUT'], 'a', encoding='utf-8') as out:
        for k, v in m.items():
            out.write(f'{k}={v}\n')
    summary = f"LocalSend v{version} | {arch} | {engine} | {revision}\n\nTag: `{m['tag']}`\n\n{reason}.\n"
    print(summary)
    with open(os.environ['GITHUB_STEP_SUMMARY'], 'a', encoding='utf-8') as out:
        out.write(summary)


def validate_zip(path, version, arch, digest):
    """Check builder output against discovery, including actual executable architecture."""
    prefix = ROOT + '/'
    with zipfile.ZipFile(path) as z:
        seen = set()
        for item in z.infolist():
            name = item.filename
            p = PurePosixPath(name)
            if (not name.startswith(prefix) or '\\' in name or p.is_absolute() or '..' in p.parts
                    or any(':' in part or part.endswith((' ', '.')) for part in p.parts)
                    or stat.S_ISLNK(item.external_attr >> 16) or name.casefold() in seen):
                raise ValueError('Unsafe or duplicate ZIP entry: ' + name)
            seen.add(name.casefold())
            if name.lower().startswith((prefix + 'Data/').lower()) and not item.is_dir() and name not in (prefix+'Data/Settings/README.txt', prefix+'Data/Received Files/README.txt'):
                raise ValueError('Unexpected Data file: ' + name)
            if name.lower() == (prefix+'App/LocalSend/settings.json').lower():
                raise ValueError('Active settings shipped in App')
        if z.testzip() is not None:
            raise ValueError('ZIP integrity check failed')
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read_string(z.read(prefix+'App/AppInfo/appinfo.ini').decode('utf-8-sig'))
        if (cfg['Version']['PackageVersion'] != version+'.0' or cfg['Version']['DisplayVersion'] != version
                or cfg['Details']['AppID'] != APP_ID or cfg['Control']['Start'] != ROOT+'.exe'):
            raise ValueError('Packaged AppInfo identity/version mismatch')
        info = z.read(prefix+'Other/Source/build-info.txt').decode('utf-8')
        for line in (f'Version: {version}', f'Architecture: {arch}', f'Verified official ZIP SHA256: {digest}'):
            if line not in info.splitlines():
                raise ValueError('Build provenance mismatch: ' + line)
        for name in (ROOT+'.exe', 'App/LocalSend/localsend_app.exe'):
            data = z.read(prefix+name)
            if len(data) < 64 or data[:2] != b'MZ':
                raise ValueError('Invalid Windows executable: '+name)
            offset = struct.unpack_from('<I', data, 60)[0]
            if offset < 64 or offset+6 > len(data) or data[offset:offset+4] != b'PE\0\0':
                raise ValueError('Missing PE signature: '+name)
            if name.startswith('App/') and struct.unpack_from('<H', data, offset+4)[0] != {'x64':0x8664, 'arm64':0xaa64}[arch]:
                raise ValueError('LocalSend executable architecture mismatch')
        for name in ('App/LocalSend/flutter_windows.dll','App/LocalSend/rust_lib_localsend_app.dll','App/LocalSend/data/flutter_assets/AssetManifest.bin','App/AppInfo/appicon.ico','Other/Source/LICENSE.txt'):
            if not z.getinfo(prefix+name).file_size:
                raise ValueError('Missing or empty required file: '+name)


def stage(version, arch, engine, revision, digest):
    m = metadata(version, arch, engine, revision)
    if not re.fullmatch(r'[a-f0-9]{64}', digest):
        raise ValueError('Invalid discovery digest')
    # Reuse the original builder, including its pinned checksum checks and launcher.
    import build_portable
    source = build_portable.build(version, arch, Path('autolatest-work'))
    validate_zip(source, version, arch, digest)
    staging = Path('autolatest-stage')
    staging.mkdir(exist_ok=False)
    with zipfile.ZipFile(source) as z:
        z.extractall(staging)
    root = staging / ROOT
    shutil.copyfile(Path(__file__).with_name('localsend-help.html'), root/'help.html')
    # Official engine reads CloseEXE from installer.ini (not the running-exe action input).
    (root/'Other/Source/installer.ini').write_text('[CheckRunning]\nCloseEXE=localsend_app.exe\nCloseName=LocalSend\n\n[MainDirectories]\nRemoveAppDirectory=true\nRemoveOtherDirectory=true\n', encoding='utf-8')
    dist = Path('autolatest-dist')
    dist.mkdir(exist_ok=False)
    output = dist / m['zip']
    with zipfile.ZipFile(output, 'x', compression=zipfile.ZIP_DEFLATED, compresslevel=6) as z:
        for p in sorted(root.rglob('*')):
            if p.is_file():
                z.write(p, p.relative_to(staging).as_posix())
    build_portable.verify_archive(output)
    validate_zip(output, version, arch, digest)
    print('Prepared validated ZIP and installer source:', output, root)


def verify_outputs(version, arch, engine, revision, digest):
    m = metadata(version, arch, engine, revision)
    dist = Path('autolatest-dist')
    paf = dist / m['paf']
    validate_zip(dist/m['zip'], version, arch, digest)
    if {p.name for p in dist.glob('*.paf.exe')} != {m['paf']}:
        raise ValueError('Unexpected or missing installer output')
    if not paf.is_file() or paf.stat().st_size <= 128:
        raise ValueError('Installer output is missing or empty')
    provenance = json.loads(Path(str(paf)+'.json').read_text(encoding='utf-8-sig'))
    if (provenance.get('app_id') != APP_ID or provenance.get('version') != version+'.0'
            or provenance.get('engine') != engine or provenance.get('folder') != ROOT):
        raise ValueError('Shared packager provenance mismatch')
    with paf.open('rb') as f:
        actual = hashlib.file_digest(f, 'sha256').hexdigest()
    if provenance.get('sha256') != actual:
        raise ValueError('Shared packager installer SHA-256 mismatch')
    print('Validated expected installer identity and SHA-256:', paf.name, actual)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('command', choices=['discover', 'stage', 'verify'])
    args = parser.parse_args()
    if args.command == 'discover':
        discover()
    else:
        values = [os.environ['BUILD_'+name] for name in ('VERSION','ARCH','ENGINE','REVISION','DIGEST')]
        (stage if args.command == 'stage' else verify_outputs)(*values)
