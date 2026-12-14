"""Build self-contained desktop ZIPs with Python 3.13."""
import argparse
import hashlib
import io
import plistlib
import shutil
import subprocess
import sys
from importlib import metadata, resources
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import pbs_installer
from portable_ffmpeg.config import DOWNLOAD_URLS, Architectures, OperatingSystems

ROOT = Path(__file__).resolve().parents[1]
DIST = ROOT / 'dist'
NAME = 'MSX Channels'
TARGETS = {
    'windows-x64': ('windows', 'x86_64', 'win_amd64', OperatingSystems.WINDOWS),
    'macos-arm64': ('macos', 'aarch64', 'macosx_12_0_arm64', OperatingSystems.OSX),
    'macos-x64': ('macos', 'x86_64', 'macosx_12_0_x86_64', OperatingSystems.OSX),
    'linux-x64': ('linux', 'x86_64', 'manylinux_2_28_x86_64', OperatingSystems.LINUX),
}


def install_python(runtime, platform, arch):
    _, link = pbs_installer.get_download_link('3.13', platform=platform, arch=arch)
    url, digest = link
    archive = DIST / url.split('/')[-1]
    if not archive.exists() or hashlib.sha256(archive.read_bytes()).hexdigest() != digest:
        pbs_installer.download(link, archive)
    pbs_installer.install_file(archive, runtime)


def install_packages(runtime, tag, ffmpeg):
    site = runtime / ('Lib' if tag == 'win_amd64' else 'lib/python3.13') / 'site-packages'
    with TemporaryDirectory() as tmp:
        subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', '--only-binary=:all:',
                        '--no-compile', '--python-version', '3.13', '--platform', tag, '--target', tmp,
                        '-r', str(ROOT / 'requirements-desktop.txt'),
                        'portable-ffmpeg-full==' + metadata.version('portable-ffmpeg')], check=True)
        payload = Path(tmp) / 'portable_ffmpeg_full/ffmpeg.tar.xz'
        (runtime / 'ffmpeg').mkdir()
        ffmpeg.download_files(runtime / 'ffmpeg', archive_url=payload.as_uri())
        shutil.copytree(tmp, site, dirs_exist_ok=True, ignore=shutil.ignore_patterns('portable_ffmpeg*', 'bin'))
    shutil.copytree(ROOT / 'msx_channels', site / 'msx_channels', ignore=shutil.ignore_patterns('__pycache__'))


def windows_launcher(folder):
    # distlib's GUI launcher resolves <launcher_dir> even after the folder is moved.
    launcher = resources.files('distlib').joinpath('w64.exe').read_bytes()
    script = io.BytesIO()
    with ZipFile(script, 'w') as archive:
        archive.writestr('__main__.py', 'from msx_channels.desktop import main\nmain()\n')
    (folder / f'{NAME}.exe').write_bytes(
        launcher + b'#!<launcher_dir>\\runtime\\pythonw.exe -I -B\n' + script.getvalue())
    license_text = metadata.distribution('distlib').read_text('licenses/LICENSE.txt')
    (folder / 'distlib-LICENSE.txt').write_text(license_text, encoding='utf-8')


def unix_launcher(folder, mac):
    if mac:
        launcher = folder / 'Contents/MacOS' / NAME
        launcher.parent.mkdir(parents=True)
        with (folder / 'Contents/Info.plist').open('wb') as file:
            plistlib.dump({'CFBundleExecutable': NAME, 'CFBundleName': NAME, 'CFBundlePackageType': 'APPL',
                           'CFBundleIdentifier': 'com.github.dexogen.msx-channels', 'LSMinimumSystemVersion': '12.0',
                           'NSLocalNetworkUsageDescription': 'Трансляция видео на телевизоры в локальной сети.'}, file)
    else:
        launcher = folder / NAME
    relative = '../Resources/runtime' if mac else 'runtime'
    launcher.write_text(f'#!/bin/sh\ncd "$(dirname "$0")/{relative}" || exit 1\n'
                        'exec ./bin/python3.13 -I -B -m msx_channels.desktop\n')
    launcher.chmod(0o755)


def build(target):
    platform, arch, tag, os_key = TARGETS[target]
    mac = platform == 'macos'
    arch_key = Architectures.ARM64 if arch == 'aarch64' else Architectures.AMD64
    DIST.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=DIST) as tmp:
        folder = Path(tmp) / (NAME + '.app' if mac else NAME)
        runtime = folder / ('Contents/Resources/runtime' if mac else 'runtime')
        runtime.mkdir(parents=True)
        install_python(runtime, platform, arch)
        install_packages(runtime, tag, DOWNLOAD_URLS[os_key][arch_key])
        if platform == 'windows':
            windows_launcher(folder)
        else:
            unix_launcher(folder, mac)
        output = shutil.make_archive(str(Path(tmp) / f'msx-channels-{target}'), 'zip', tmp, folder.name)
        print(Path(output).replace(DIST / Path(output).name))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('targets', choices=TARGETS, nargs='+')
    for target in parser.parse_args().targets:
        build(target)
