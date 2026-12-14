import html
import logging
import re
from aiohttp import web
from . import __version__
from .admin import add_admin
from .config import Settings
from .library import Library


def origin(request, settings):
    if settings.public_url:
        return settings.public_url
    scheme = request.headers.get('X-Forwarded-Proto', request.scheme).split(',')[0].strip()
    if scheme not in ('http', 'https'):
        scheme = request.scheme
    return f'{scheme}://{request.host}'


def create_app(settings=None):
    settings = settings or Settings.from_env()
    library = Library(settings)

    async def lifecycle(app):
        await library.start()
        yield
        await library.stop()

    @web.middleware
    async def headers(request, handler):
        admin = request.path.startswith('/admin')
        if request.method == 'OPTIONS':
            response = web.Response(status=403 if admin else 204)
        else:
            try:
                response = await handler(request)
            except web.HTTPException as error:
                response = error
        response.headers.update({'Cache-Control': 'no-store', 'X-Content-Type-Options': 'nosniff'})
        if not admin:
            response.headers.update({
                'Access-Control-Allow-Origin': '*',
                'Access-Control-Allow-Methods': 'GET, HEAD, OPTIONS',
                'Access-Control-Allow-Headers': 'Range, Content-Type',
                'Access-Control-Expose-Headers': 'Content-Length, Content-Range',
            })
        else:
            response.headers.update({'X-Frame-Options': 'DENY', 'Referrer-Policy': 'same-origin'})
        return response

    async def health(request):
        alive = bool(library.tasks) and all(not task.done() for task in library.tasks)
        return web.json_response({'status': 'ok' if alive else 'error'}, status=200 if alive else 503)

    async def ready(request):
        count = len(library.timelines)
        return web.json_response({'ready': count, 'total': len(library.rows)}, status=200 if count else 503)

    async def start(request):
        return web.json_response({'name': 'MSX Channels', 'version': __version__,
                                  'parameter': f'content:{origin(request, settings)}/msx/channels.json'})

    def streams():
        for channel in library.channels():
            if not channel['playing']:
                continue
            title = channel['title']
            if channel['hdr']:
                label = 'HDR10' if channel['hdr'] == 'PQ' else 'HDR HLG'
                yield channel, f'{title} · {label}', 'hdr.m3u8'
                title += ' · SDR'
            yield channel, title, 'index.m3u8'

    async def catalog(request):
        base = origin(request, settings)
        items = [{'title': title, 'playerLabel': title,
                  'image': f"{base}/assets/{c['active_asset']}/thumbnail.jpg",
                  'action': f"video:{base}/hls/{c['id']}/{name}",
                  'properties': {'progress:display': 'false', 'button:restart:display': 'false'}}
                 for c, title, name in streams()]
        if not items:
            items = [{'title': 'Нет готовых каналов', 'text': 'Создайте канал в админке и дождитесь подготовки видео.',
                      'action': f'content:{base}/msx/channels.json'}]
        return web.json_response({'name': 'MSX Channels', 'version': __version__, 'cache': False,
                                  'headline': 'MSX Channels', 'template': {'type': 'separate', 'layout': '0,0,4,3'},
                                  'items': items})

    async def playlist(request):
        base = origin(request, settings)
        lines = ['#EXTM3U']
        for c, title, name in streams():
            lines += [f'#EXTINF:-1 group-title="MSX Channels",{title}', f"{base}/hls/{c['id']}/{name}"]
        return web.Response(text='\n'.join(lines) + '\n', content_type='application/x-mpegURL')

    async def manifest(request):
        identifier = request.match_info['id']
        name = request.match_info['name']
        timeline = library.timelines.get(identifier)
        if timeline is None:
            if identifier in library.rows:
                raise web.HTTPServiceUnavailable(text='Channel is preparing', headers={'Retry-After': '5'})
            raise web.HTTPNotFound()
        base = origin(request, settings)
        if name != 'index':
            timeline = library.hdr_timelines.get(identifier)
            if timeline is None:
                # The channel may have switched from HDR to an SDR-only source.
                raise web.HTTPTemporaryRedirect(location=f'/hls/{identifier}/index.m3u8')
        timeline.tick()
        if name == 'hdr':
            asset = timeline.asset
            body = ('#EXTM3U\n#EXT-X-VERSION:7\n'
                    f'{asset.stream_info},VIDEO-RANGE={asset.video_range}\n'
                    f'{base}/hls/{identifier}/hdr-media.m3u8\n')
        else:
            body = timeline.manifest(base)
        return web.Response(text=body, content_type='application/vnd.apple.mpegurl')

    async def asset_file(request):
        key, name = request.match_info['key'], request.match_info['name']
        if not re.fullmatch(r'[a-f0-9]{64}', key) or not re.fullmatch(r'segment-\d+\.(ts|m4s)|init\.mp4|thumbnail\.jpg', name):
            raise web.HTTPNotFound()
        path = settings.cache / key / name
        if not path.is_file():
            raise web.HTTPNotFound()
        mime = {'.jpg': 'image/jpeg', '.ts': 'video/mp2t', '.mp4': 'video/mp4', '.m4s': 'video/iso.segment'}[path.suffix]
        return web.FileResponse(path, headers={'Content-Type': mime})

    async def index(request):
        base = origin(request, settings)
        host = base.split('://', 1)[1]
        local = re.fullmatch(r'(?:localhost|127\.0\.0\.1|\[::1\])(?::(\d+))?', host, re.I)
        address = (f'IP компьютера в сети телевизора и порт {local[1] or settings.port}'
                   if local else f'<code>{html.escape(host)}</code>')
        cards = []
        for c, title, name in streams():
            cards.append(f"<article><h2>{html.escape(title)}</h2><img src='/assets/{c['active_asset']}/thumbnail.jpg' alt=''><p><a href='/hls/{c['id']}/{name}'>HLS-поток</a></p></article>")
        if not cards:
            cards.append('<p>Создайте канал в админке. После подготовки он появится здесь и в MSX.</p>')
        page = """<!doctype html><html lang="ru"><meta charset="utf-8">
<meta name="viewport" content="width=device-width"><meta http-equiv="refresh" content="30">
<title>MSX Channels</title><style>
body{margin:3rem auto;max-width:1100px;padding:0 1rem;background:#101216;color:#eee;font:17px system-ui}
a{color:#9bcfff}code{color:#b8ead2}section{display:grid;grid-template-columns:repeat(auto-fit,minmax(270px,1fr));gap:1rem}
article{padding:1rem;background:#20232b;border-radius:12px;overflow-wrap:anywhere}h2{font-size:1.2rem}
img{width:100%;height:230px;object-fit:contain;background:#000}p{line-height:1.7}
</style><h1>MSX Channels</h1><p>Media Station X → Settings → Start Parameter → Setup<br>
Адрес: """ + address + """.
Для HTTPS включите замок.</p><p>Каждый канал непрерывно повторяет выбранный ролик.</p><section>"""
        page += ''.join(cards) + '</section><p><a href="/channels.m3u">M3U-плейлист</a> · <a href="/admin">Управление каналами</a></p></html>'
        return web.Response(text=page, content_type='text/html')

    app = web.Application(middlewares=[headers], client_max_size=settings.max_upload_bytes + 1024 * 1024)
    app.cleanup_ctx.append(lifecycle)
    for path, handler in [('/', index), ('/healthz', health), ('/readyz', ready),
                          ('/msx/start.json', start), ('/msx/channels.json', catalog), ('/channels.m3u', playlist),
                          ('/hls/{id}/{name:index|hdr|hdr-media}.m3u8', manifest), ('/segments/{key}/{name}', asset_file),
                          ('/assets/{key}/{name}', asset_file)]:
        app.router.add_get(path, handler)
    add_admin(app, settings, library)
    async def options(request):
        return web.Response(status=204)
    app.router.add_route('OPTIONS', '/{path:.*}', options)
    return app


def main():
    logging.basicConfig(level=logging.INFO, format='%(asctime)s %(levelname)s %(message)s')
    settings = Settings.from_env()
    web.run_app(create_app(settings), host='0.0.0.0', port=settings.port, access_log=None, print=None)


if __name__ == '__main__':
    main()
