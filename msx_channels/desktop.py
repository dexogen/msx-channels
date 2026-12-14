"""Локальный запуск MSX Channels с окном для владельца компьютера."""
import asyncio
import errno
import os
import secrets
import shutil
import socket
import subprocess
import sys
import webbrowser
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from ipaddress import IPv4Address
from pathlib import Path

from aiohttp import web

from .app import create_app
from .config import Settings


def data_directory():
    if sys.platform == 'win32':
        return Path(os.environ['LOCALAPPDATA']) / 'MSX Channels'
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'MSX Channels'
    return Path(os.getenv('XDG_DATA_HOME', Path.home() / '.local/share')) / 'msx-channels'


def desktop_settings(data, ffmpeg_dir=None):
    settings = Settings(media=data / 'videos', database=data / 'channels.sqlite3',
                        cache=data / 'cache', admin_password=secrets.token_urlsafe(18),
                        ffmpeg_dir=ffmpeg_dir)
    for name in ('ffmpeg', 'ffprobe'):
        if not shutil.which(settings.executable(name)):
            raise RuntimeError(f'Не найден {name}. Распакуйте архив приложения целиком.')
    settings.media.mkdir(parents=True, exist_ok=True)
    return settings


def tv_addresses(port):
    import psutil

    states = psutil.net_if_stats()
    addresses = {}
    for name, entries in psutil.net_if_addrs().items():
        if name not in states or not states[name].isup:
            continue
        for entry in entries:
            if entry.family == socket.AF_INET:
                ip = IPv4Address(entry.address)
                if not (ip.is_loopback or ip.is_unspecified or ip.is_link_local):
                    addresses[ip] = name
    return [(f'{ip}:{port}', addresses[ip]) for ip in sorted(addresses, key=lambda ip: (not ip.is_private, ip))]


async def serve(runner, listener, started):
    try:
        await runner.setup()
        await web.SockSite(runner, listener).start()
        stop = asyncio.Event()
        loop = asyncio.get_running_loop()
        started.set_result(lambda: loop.call_soon_threadsafe(stop.set))
        await stop.wait()
    except Exception as error:
        if not started.done():
            started.set_exception(error)
        raise
    finally:
        await runner.cleanup()


@contextmanager
def running_server(settings, host='0.0.0.0'):
    # Reserve the port before another instance can start scanning the same library.
    try:
        listener = socket.create_server((host, settings.port))
    except OSError as error:
        if error.errno == errno.EADDRINUSE or getattr(error, 'winerror', None) == 10048:
            raise RuntimeError(f'Порт {settings.port} занят. Проверьте, не запущена ли вторая копия MSX Channels.') from error
        raise
    # Keep Tk on the main thread. Native dialogs must never pause the HLS clock.
    started = Future()
    with listener, ThreadPoolExecutor(max_workers=1) as worker:
        runner = web.AppRunner(create_app(settings), access_log=None, shutdown_timeout=3)
        server = worker.submit(asyncio.run, serve(runner, listener, started))
        stop = started.result()
        try:
            yield listener.getsockname()[1]
        finally:
            stop()
            server.result()


def show_window(root, settings):
    from tkinter import font, ttk

    root.title('MSX Channels')
    root.resizable(False, False)
    frame = ttk.Frame(root, padding=24)
    frame.pack()
    heading = font.nametofont('TkDefaultFont').copy()
    heading.configure(weight='bold', size=13)
    address_font = font.nametofont('TkFixedFont').copy()
    address_font.configure(weight='bold', size=16)
    ttk.Label(frame, text='Адрес для телевизора', font=heading).pack(anchor='w')
    addresses = ttk.Frame(frame)
    addresses.pack(anchor='w', pady=(8, 10))
    previous = None

    def refresh():
        nonlocal previous
        try:
            values = tv_addresses(settings.port)
        except OSError:
            values = []
        if values != previous:
            for widget in addresses.winfo_children():
                widget.destroy()
            for row, (address, network) in enumerate(values):
                ttk.Label(addresses, text=address, font=address_font).grid(row=row, column=0, sticky='w')
                ttk.Label(addresses, text=network, wraplength=180).grid(row=row, column=1, padx=12, sticky='w')
            if not values:
                ttk.Label(addresses, text='Подключите компьютер к сети телевизора.').pack()
            previous = values
        root.after(5000, refresh)

    refresh()
    ttk.Label(frame, text='Media Station X → Settings → Start Parameter → Setup\n'
              'Выберите адрес из сети телевизора. Выключите HTTPS.').pack(anchor='w')
    ttk.Separator(frame).pack(fill='x', pady=18)
    ttk.Label(frame, text='Управление каналами', font=heading).pack(anchor='w')
    ttk.Label(frame, text='Логин admin. Пароль меняется при каждом запуске.').pack(anchor='w', pady=6)

    def copy_password():
        root.clipboard_clear()
        root.clipboard_append(settings.admin_password)
        copy.configure(text='Пароль скопирован')

    def open_admin():
        webbrowser.open(f'http://127.0.0.1:{settings.port}/admin')

    def open_media():
        if sys.platform == 'win32':
            os.startfile(settings.media)
        else:
            subprocess.Popen(['open' if sys.platform == 'darwin' else 'xdg-open', settings.media])

    buttons = ttk.Frame(frame)
    buttons.pack(fill='x', pady=(4, 10))
    copy = ttk.Button(buttons, text='Скопировать пароль', command=copy_password)
    copy.pack(side='left')
    ttk.Button(buttons, text='Открыть админку', command=open_admin).pack(side='right')
    ttk.Button(frame, text='Открыть папку с видео', command=open_media).pack(fill='x')
    ttk.Separator(frame).pack(fill='x', pady=18)
    ttk.Label(frame, text='Окно можно свернуть. При закрытии окна или переходе\n'
              'компьютера в сон трансляция остановится.').pack(anchor='w')
    root.deiconify()
    root.mainloop()


def main():
    import tkinter as tk
    from tkinter import messagebox

    root = tk.Tk()
    root.withdraw()
    try:
        binaries = Path(sys.prefix) / 'ffmpeg'
        settings = desktop_settings(data_directory(), binaries if binaries.is_dir() else None)
        with running_server(settings):
            show_window(root, settings)
    except Exception as error:
        messagebox.showerror('MSX Channels', f'Не удалось запустить трансляцию.\n{error}', parent=root)


if __name__ == '__main__':
    main()
