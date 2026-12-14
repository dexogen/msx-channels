"""Also runnable with the interpreter from an unpacked desktop ZIP."""
import http.cookiejar
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.request
from dataclasses import replace
from pathlib import Path

from msx_channels.desktop import desktop_settings, running_server
from msx_channels.store import Store

BIN = Path(sys.prefix) / 'ffmpeg'
HOST = '127.0.0.1'


def run_tool(settings, name, *args):
    return subprocess.check_output([settings.executable(name), '-v', 'error', *args], timeout=30,
                                   stderr=subprocess.PIPE, creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))


def wait_until(check):
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.1)
    raise AssertionError('Timed out waiting for video')


class DesktopTest(unittest.TestCase):
    def setUp(self):
        if not BIN.is_dir() and not (shutil.which('ffmpeg') and shutil.which('ffprobe')):
            self.skipTest('FFmpeg required')
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.data = Path(folder.name) / 'Каналы 100%'

    def settings(self):
        settings = desktop_settings(self.data, BIN if BIN.is_dir() else None)
        return replace(settings, port=0, scan_interval=0.1, settle_seconds=0.1)

    def test_second_launch(self):
        settings = self.settings()
        with running_server(settings, HOST) as port:
            with self.assertRaisesRegex(RuntimeError, str(port)):
                with running_server(replace(settings, port=port), HOST):
                    self.fail('Duplicate server started')

    def test_tv(self):
        settings = self.settings()
        video = settings.media / 'Море на закате.mp4'
        run_tool(settings, 'ffmpeg', '-f', 'lavfi', '-i', 'color=blue:s=160x120:d=2', '-c:v', 'libx264', video)
        admin = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))
        tv = urllib.request.build_opener(urllib.request.ProxyHandler({}))

        def api(path, body=None):
            payload = None if body is None else json.dumps(body).encode()
            req = urllib.request.Request(base + '/admin' + path, data=payload,
                                         headers={'Content-Type': 'application/json', 'X-MSX-Admin': '1'})
            with admin.open(req, timeout=5) as response:
                return json.load(response)

        def channels():
            with tv.open(base + '/msx/start.json', timeout=5) as response:
                catalog = json.load(response)['parameter'].removeprefix('content:')
            self.assertEqual(catalog, base + '/msx/channels.json')
            with tv.open(catalog, timeout=5) as response:
                return json.load(response)['items']

        with running_server(settings, HOST) as port:
            base = f'http://{HOST}:{port}'
            with tv.open(base + '/admin', timeout=5) as response:
                self.assertIn(b'loginForm', response.read())
            api('/login', {'username': 'admin', 'password': settings.admin_password})
            wait_until(lambda: api('/api/status')['videos'])
            channel = api('/api/channels', {'title': 'Рамка', 'video': video.name})
            wait_until(lambda: channels()[0]['action'].startswith('video:'))
            self.assertEqual(channels()[0]['action'], 'video:' + base + channel['url'])
            with tv.open(base + channel['url'], timeout=5) as response:
                playlist = response.read().decode()
            self.assertNotIn('#EXT-X-ENDLIST', playlist)
            segment = next(line for line in playlist.splitlines() if line.startswith('http'))
            with tv.open(segment, timeout=5) as response:
                self.assertEqual(response.read(1), b'\x47')

        restarted = self.settings()
        self.assertNotEqual(settings.admin_password, restarted.admin_password)
        with running_server(restarted, HOST) as port:
            base = f'http://{HOST}:{port}'
            wait_until(lambda: channels()[0]['action'].startswith('video:'))
            self.assertEqual(channels()[0]['action'], 'video:' + base + channel['url'])

    def test_hdr_and_sdr_on_the_same_channel(self):
        settings = self.settings()
        store = Store(settings.database)
        formats = {'PQ': 'smpte2084', 'HLG': 'arib-std-b67'}
        for label, transfer in formats.items():
            video = settings.media / f'{label}.mp4'
            params = f'pools=none:frame-threads=1:log-level=error:colorprim=bt2020:transfer={transfer}:colormatrix=bt2020nc'
            if label == 'PQ':
                params += ':master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400'
            color = 'red' if label == 'PQ' else 'blue'
            run_tool(settings, 'ffmpeg', '-f', 'lavfi', '-i', f'color={color}:s=160x120:d=3,format=yuv420p10le',
                     '-c:v', 'libx265', '-preset', 'ultrafast', '-x265-params', params, video)
            store.save(label, video.name, 90)
        store.close()

        def catalog():
            with urllib.request.urlopen(base + '/msx/channels.json', timeout=5) as response:
                return {item['title']: item['action'].removeprefix('video:') for item in json.load(response)['items']}

        def probe(url):
            return json.loads(run_tool(settings, 'ffprobe', '-select_streams', 'v:0', '-read_intervals', '%+#10',
                                       '-show_frames', '-show_entries', 'frame=side_data_list:stream=codec_name,profile,'
                                       'width,height,pix_fmt,color_space,color_transfer,color_primaries', '-of', 'json', url))

        with running_server(settings, HOST) as port:
            base = f'http://{HOST}:{port}'
            wait_until(lambda: len(catalog()) == 4)
            urls = catalog()
            for label, transfer in formats.items():
                hdr_url = urls[label + (' · HDR10' if label == 'PQ' else ' · HDR HLG')]
                with urllib.request.urlopen(hdr_url, timeout=5) as response:
                    self.assertIn('VIDEO-RANGE=' + label, response.read().decode())
                info = probe(hdr_url)
                hdr = info['streams'][0]
                self.assertEqual((hdr['codec_name'], hdr['profile'], hdr['pix_fmt']), ('hevc', 'Main 10', 'yuv420p10le'))
                self.assertEqual((hdr['color_transfer'], hdr['color_primaries'], hdr['color_space']),
                                 (transfer, 'bt2020', 'bt2020nc'))
                self.assertEqual((hdr['width'], hdr['height']), (120, 160))
                if label == 'PQ':
                    metadata = info['frames'][0]['side_data_list']
                    self.assertTrue(any(item.get('max_content') == 1000 for item in metadata))
                    self.assertTrue(any(item.get('red_x') == '34000/50000' for item in metadata))
                sdr_url = urls[label + ' · SDR']
                sdr = probe(sdr_url)['streams'][0]
                self.assertEqual((sdr['codec_name'], sdr['pix_fmt'], sdr['color_transfer']), ('h264', 'yuv420p', 'bt709'))
                # Color tags alone cannot detect highlights washed out by the tone mapper.
                for url in (hdr_url, sdr_url):
                    red, green, blue = run_tool(settings, 'ffmpeg', '-i', url, '-frames:v', '1',
                                                '-vf', 'scale=1:1', '-pix_fmt', 'rgb24', '-f', 'rawvideo', '-')
                    if label == 'PQ':
                        self.assertGreater(red, max(green, blue) + 60)
                    else:
                        self.assertGreater(blue, max(green, red) + 60)


if __name__ == '__main__':
    import tkinter
    from msx_channels.desktop import tv_addresses

    root = tkinter.Tk()
    root.withdraw()
    root.destroy()
    tv_addresses(8080)
    unittest.main()
