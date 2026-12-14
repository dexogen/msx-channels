import asyncio
import hashlib
import json
import shutil
import subprocess
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path

from .config import Settings

_CACHE_LOCKS = {}

EXTENSIONS = {'.mp4', '.m4v', '.mov', '.mkv', '.webm', '.avi', '.ts', '.m2ts', '.mpg', '.mpeg'}
HDR_TRANSFERS = {'smpte2084': 'PQ', 'arib-std-b67': 'HLG'}


def fingerprint(path: Path):
    stat = path.stat()
    return stat.st_size, stat.st_mtime_ns, stat.st_ino


def discover(root: Path):
    if not root.is_dir():
        raise ValueError(f'Media directory does not exist: {root}')
    result = {}
    resolved = root.resolve()
    for path in sorted(root.rglob('*')):
        relative = path.relative_to(root)
        if any(part.startswith('.') for part in relative.parts):
            continue
        if path.suffix.lower() not in EXTENSIONS or path.is_symlink():
            continue
        try:
            if path.is_file() and path.resolve().is_relative_to(resolved):
                result[relative.as_posix()] = fingerprint(path)
        except FileNotFoundError:
            continue
    return result


def channel_id(relative: str, rotation: int):
    return hashlib.sha256(relative.encode()).hexdigest()[:16] + f'-r{rotation}'


def content_hash(path: Path):
    with path.open('rb') as file:
        return hashlib.file_digest(file, 'sha256').hexdigest()


async def terminate(process):
    if process is not None and process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), 5)
        except asyncio.TimeoutError:
            process.kill()
            await process.wait()


async def command(*args, timeout=None, cwd=None):
    process = await asyncio.create_subprocess_exec(
        *map(str, args), cwd=cwd, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
    try:
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout)
        if process.returncode:
            raise ValueError(stderr.decode(errors='replace')[-1500:].strip() or f'Exit {process.returncode}')
        return stdout
    finally:
        await terminate(process)


def video_filter(rotation: int, fps: int, video, hdr=False):
    rotation_filter = {0: '', 90: 'transpose=clock,', 180: 'hflip,vflip,', 270: 'transpose=cclock,'}[rotation]
    source = f'[0:{video["index"]}]'
    output = 'format=yuv420p'
    if video.get('color_transfer') in HDR_TRANSFERS:
        # Keep ten bits through rotation and scaling. Only the SDR copy is tone mapped.
        inputs = ('pin=bt2020:' if not video.get('color_primaries') else '')
        inputs += 'min=bt2020nc:' if not video.get('color_space') else ''
        if hdr:
            output = f'zscale={inputs}p=bt2020:m=bt2020nc:r=limited,format=yuv420p10le'
        else:
            output = (f'zscale={inputs}t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,'
                      'tonemap=tonemap=hable:desat=0,zscale=t=bt709:m=bt709:r=limited:d=error_diffusion,'
                      'format=yuv420p')
    else:
        # Чёрная подложка того же размера учитывает alpha и autorotate исходника.
        source += ('split[fg][bg];[bg]lutrgb=r=0:g=0:b=0,format=rgb24[black];'
                   '[black][fg]overlay=shortest=1:format=auto,')
    return (
        source + rotation_filter +
        "scale=w='if(gte(iw,ih),min(iw,1920),min(iw,1080))':"
        "h='if(gte(iw,ih),min(ih,1080),min(ih,1920))':"
        f'force_original_aspect_ratio=decrease:force_divisible_by=2,setsar=1,fps={fps},{output}[v]'
    )


async def hdr10_metadata(settings, path, video):
    # HEVC static metadata may be attached to decoded frames rather than the stream.
    probe = json.loads(await command(
        settings.executable('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-select_streams', video['index'], '-read_intervals', '%+#12', '-show_frames',
        '-show_entries', 'frame=side_data_list', '-of', 'json', path, timeout=30))
    metadata = {item['side_data_type']: item for source in [video, *probe.get('frames', [])]
                for item in source.get('side_data_list', [])}
    params = ['hdr10=1']
    if display := metadata.get('Mastering display metadata'):
        def coordinate(key, scale=50000):
            return round(Fraction(display[key]) * scale)

        try:
            values = ''.join(f'{label}({coordinate(name + "_x")},{coordinate(name + "_y")})'
                             for label, name in [('G', 'green'), ('B', 'blue'), ('R', 'red'), ('WP', 'white_point')])
            values += f'L({coordinate("max_luminance", 10000)},{coordinate("min_luminance", 10000)})'
            params.append('master-display=' + values)
        except (KeyError, ValueError, ZeroDivisionError):
            pass  # Partial metadata cannot be represented by x265's master-display.
    if light := metadata.get('Content light level metadata'):
        params.append(f'max-cll={int(light["max_content"])},{int(light["max_average"])}')
    return params


@dataclass(frozen=True)
class Asset:
    key: str
    directory: Path
    segments: tuple[tuple[float, str], ...]
    hdr: 'Asset | None' = None
    video_range: str = 'SDR'
    stream_info: str = ''

    @property
    def thumbnail(self):
        return self.directory / 'thumbnail.jpg'


def read_asset(directory: Path, video_range='SDR'):
    parts = []
    duration = None
    playlist = 'index.m3u8' if video_range == 'SDR' else f'hdr-{video_range}.m3u8'
    for line in (directory / playlist).read_text().splitlines():
        if line.startswith('#EXTINF:'):
            duration = float(line.split(':', 1)[1].split(',')[0])
        elif line and not line.startswith('#') and duration is not None:
            if Path(line).name != line or not (directory / line).is_file() or duration <= 0:
                raise ValueError('Invalid cached segment')
            parts.append((duration, line))
            duration = None
    if not parts or not (directory / 'thumbnail.jpg').is_file():
        raise ValueError('Incomplete prepared video')
    if video_range != 'SDR':
        master = (directory / 'master.m3u8').read_text()
        info = next((line for line in master.splitlines() if line.startswith('#EXT-X-STREAM-INF:')), None)
        if not info or not (directory / 'init.mp4').is_file():
            raise ValueError('Incomplete HDR stream')
        return Asset(directory.name, directory, tuple(parts), video_range=video_range, stream_info=info)
    hdr = next((read_asset(directory, name) for name in HDR_TRANSFERS.values()
                if (directory / f'hdr-{name}.m3u8').is_file()), None)
    return Asset(directory.name, directory, tuple(parts), hdr=hdr)


async def prepare(path: Path, rotation: int, settings: Settings):
    digest = await asyncio.to_thread(content_hash, path)
    profile = f'hls-v2:{rotation}:{settings.fps}:{settings.crf}'
    key = hashlib.sha256(f'{digest}:{profile}'.encode()).hexdigest()
    lock = _CACHE_LOCKS.setdefault(str(settings.cache / key), asyncio.Lock())
    async with lock:
        return await _prepare_locked(path, rotation, settings, key)


async def _prepare_locked(path, rotation, settings, key):
    target = settings.cache / key
    if target.is_dir():
        return read_asset(target)
    probe = json.loads(await command(
        settings.executable('ffprobe'), '-v', 'error', '-protocol_whitelist', 'file,pipe',
        '-show_streams', '-show_format', '-of', 'json', path, timeout=30))
    video = next((s for s in probe.get('streams', []) if s['codec_type'] == 'video'
                  and not s.get('disposition', {}).get('attached_pic')), None)
    if not video:
        raise ValueError('No video stream found')
    transfer = video.get('color_transfer')
    video_range = HDR_TRANSFERS.get(transfer)
    audio = next((s for s in probe['streams'] if s['codec_type'] == 'audio'), None)
    temporary = settings.cache / f'.{key}.tmp'
    shutil.rmtree(temporary, ignore_errors=True)
    temporary.mkdir()
    args = [settings.executable('ffmpeg'), '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
            '-threads', str(settings.threads), '-protocol_whitelist', 'file,pipe', '-i', str(path.absolute())]
    if not audio:
        args += ['-f', 'lavfi', '-i', 'anullsrc=r=48000:cl=stereo']
    args += ['-filter_complex_threads', '1', '-filter_complex']
    common = ['-map', '[v]', '-map', f'0:{audio["index"]}' if audio else '1:a:0',
              '-map_metadata', '-1', '-preset', 'fast', '-crf', str(settings.crf),
              '-maxrate', '8M', '-bufsize', '16M', '-g', str(settings.fps * 2),
              '-threads', str(settings.threads), '-c:a', 'aac', '-b:a', '128k',
              '-ac', '2', '-ar', '48000', '-af', 'apad', '-shortest',
              '-f', 'hls', '-hls_time', '2', '-hls_list_size', '0', '-hls_playlist_type', 'vod',
              '-hls_flags', 'independent_segments']
    sdr = ['-c:v', 'libx264', '-profile:v', 'high', '-level:v', '4.2',
           '-keyint_min', str(settings.fps * 2), '-sc_threshold', '0']
    if video_range:
        sdr += ['-color_primaries', 'bt709', '-color_trc', 'bt709', '-colorspace', 'bt709']
    try:
        # Keep drive letters, backslashes and '%' in desktop paths out of HLS filenames.
        await command(*args, video_filter(rotation, settings.fps, video), *common, *sdr,
                      '-hls_segment_options', 'mpegts_flags=+initial_discontinuity',
                      '-hls_segment_filename', 'segment-%06d.ts', 'index.m3u8', cwd=temporary)
        if video_range:
            params = ['pools=none', f'frame-threads={settings.threads}', 'log-level=error',
                      'open-gop=0', 'scenecut=0']
            if video_range == 'PQ':
                params += await hdr10_metadata(settings, path, video)
            await command(*args, video_filter(rotation, settings.fps, video, hdr=True), *common,
                          '-c:v', 'libx265', '-profile:v', 'main10', '-tag:v', 'hvc1',
                          '-x265-params', ':'.join(params), '-color_primaries', 'bt2020',
                          '-color_trc', transfer, '-colorspace', 'bt2020nc',
                          '-hls_segment_type', 'fmp4', '-master_pl_name', 'master.m3u8',
                          '-hls_segment_filename', 'segment-%06d.m4s', f'hdr-{video_range}.m3u8', cwd=temporary)
        await command(settings.executable('ffmpeg'), '-hide_banner', '-nostdin', '-loglevel', 'error', '-y',
                      '-i', 'index.m3u8', '-vf', 'scale=480:-2', '-frames:v', '1',
                      '-update', '1', 'thumbnail.jpg', cwd=temporary)
        read_asset(temporary)
        temporary.replace(target)
    finally:
        shutil.rmtree(temporary, ignore_errors=True)
    return read_asset(target)
