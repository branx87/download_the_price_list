"""Тесты полного SOCKS5-handshake в _probe_proxy.

Поднимает настоящий SOCKS5-сервер на localhost с разным поведением
и проверяет, что проба отличает рабочий прокси от сломанного.

Запуск:
    python tests/test_proxy_probe.py
"""

import asyncio
import socket
import sys
import threading
import time
import types
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


# ── Заглушки внешних зависимостей (в этом окружении их нет) ────────────────
def _install_stubs():
    class TransportError(Exception):
        pass

    class NetworkError(TransportError):
        pass

    class ReadError(NetworkError):
        pass

    class TimeoutException(TransportError):
        pass

    class HTTPError(Exception):
        pass

    fake_httpx = types.ModuleType('httpx')
    for name, cls in [
        ('TransportError', TransportError), ('NetworkError', NetworkError),
        ('ReadError', ReadError), ('TimeoutException', TimeoutException),
        ('HTTPError', HTTPError),
    ]:
        setattr(fake_httpx, name, cls)
    sys.modules['httpx'] = fake_httpx

    fake_requests = types.ModuleType('requests')

    class _Exc(Exception):
        pass

    class _ReqExc:
        ConnectionError = type('ConnectionError', (_Exc,), {})
        Timeout = type('Timeout', (_Exc,), {})

    fake_requests.exceptions = _ReqExc
    sys.modules['requests'] = fake_requests

    fake_telegram = types.ModuleType('telegram')
    fake_telegram_ext = types.ModuleType('telegram.ext')
    fake_telegram_ext.Application = type('App', (), {})
    sys.modules['telegram'] = fake_telegram
    sys.modules['telegram.ext'] = fake_telegram_ext

    fake_zoneinfo = types.ModuleType('zoneinfo')
    fake_zoneinfo.ZoneInfo = type('TZ', (), {'__init__': lambda s, *a, **k: None})
    sys.modules['zoneinfo'] = fake_zoneinfo

    fake_config = types.ModuleType('config.settings')

    class _Settings:
        ERP_BASE_URL = 'http://x'
        NOTIFY_CHAT_ID = 1
        DATABASE_URL = 'sqlite://'
        PROXY_URL = ''
        PROXY_URLS = ''

    fake_config.settings = _Settings()
    sys.modules['config.settings'] = fake_config


_install_stubs()

import importlib.util  # noqa: E402

_spec = importlib.util.spec_from_file_location(
    'sched',
    str(Path(__file__).resolve().parent.parent / 'bot' / 'scheduler.py'),
)
sched = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sched)


# ── Локальный SOCKS5-сервер для тестов ─────────────────────────────────────
def start_socks5(mode: str):
    """Поднимает SOCKS5-сервер с заданным поведением.

    mode:
      noauth        — без авторизации, всё работает
      auth_ok       — требует логин/пароль, отвечает корректно (ver=1, status=0)
      auth_badver   — требует логин/пароль, отвечает с НЕВЕРНЫМ ver=5
                      (именно это вызывает «Malformed reply» в socksio)
      auth_close    — рвёт соединение на шаге авторизации
      silent        — принимает TCP, но не отвечает
      connect_fail  — авторизация ок, но CONNECT отклоняется
    """
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind(('127.0.0.1', 0))
    srv.listen(5)
    port = srv.getsockname()[1]

    def handle(conn):
        try:
            hdr = conn.recv(2)
            if len(hdr) < 2:
                return
            conn.recv(hdr[1])  # методы
            if mode == 'silent':
                time.sleep(10)
                return
            if mode.startswith('auth'):
                conn.sendall(b'\x05\x02')          # требуем логин/пароль
                conn.recv(1)                       # VER
                ulen = conn.recv(1)[0]
                conn.recv(ulen)                    # UNAME
                plen = conn.recv(1)[0]
                conn.recv(plen)                    # PASSWD
                if mode == 'auth_ok':
                    conn.sendall(b'\x01\x00')      # ver=1, status=0 (успех)
                elif mode == 'auth_badver':
                    conn.sendall(b'\x05\x00')      # НЕВЕРНЫЙ ver → socksio: Malformed reply
                elif mode == 'auth_close':
                    conn.close()
                    return
            else:
                conn.sendall(b'\x05\x00')          # no-auth

            req = conn.recv(4)
            atyp = req[3]
            if atyp == 3:
                ln = conn.recv(1)[0]
                conn.recv(ln)
            conn.recv(2)                           # порт
            if mode == 'connect_fail':
                conn.sendall(b'\x05\x05\x00\x01' + b'\x00' * 4 + b'\x00\x00')
            else:
                conn.sendall(b'\x05\x00\x00\x01' + b'\x00' * 4 + b'\x00\x00')
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass

    def run():
        try:
            while True:
                conn, _ = srv.accept()
                threading.Thread(target=handle, args=(conn,), daemon=True).start()
        except OSError:
            pass

    threading.Thread(target=run, daemon=True).start()
    return srv, port


def probe(mode: str, with_auth: bool = True, timeout: float = 3.0):
    srv, port = start_socks5(mode)
    creds = 'user:pass@' if with_auth else ''
    url = f'socks5://{creds}127.0.0.1:{port}'
    ok, desc = asyncio.run(sched._probe_proxy(url, timeout=timeout))
    srv.close()
    time.sleep(0.1)
    return ok, desc


def main() -> int:
    failures = []

    def check(label, cond, extra=''):
        status = 'PASS' if cond else 'FAIL'
        print(f'  {status}: {label}')
        if not cond:
            failures.append(label)
        if extra:
            print(f'         {extra}')

    print('TEST 1: SOCKS5 без авторизации → ok')
    ok, desc = probe('noauth', with_auth=False)
    print(f'         {desc}')
    check('no-auth прокси признан рабочим', ok)

    print()
    print('TEST 2: SOCKS5 с логином/паролем → ok')
    ok, desc = probe('auth_ok')
    print(f'         {desc}')
    check('user/pass прокси признан рабочим', ok)
    check('в описании есть «логин/пароль принят»', 'логин/пароль принят' in desc)

    print()
    print('TEST 3: БИТЫЙ auth-reply (ver=5) → FAIL с hex байтов')
    ok, desc = probe('auth_badver')
    print(f'         {desc}')
    check('битый прокси отвергнут', not ok)
    check('в тексте есть «НЕВЕРНЫЙ ответ на авторизацию»', 'НЕВЕРНЫЙ ответ на авторизацию' in desc)
    check('в тексте есть сырые байты 0500', '0500' in desc)
    check('в тексте есть предупреждение про Malformed reply', 'Malformed reply' in desc)

    print()
    print('TEST 4: прокси рвёт соединение на авторизации → FAIL')
    ok, desc = probe('auth_close')
    print(f'         {desc}')
    check('обрыв на авторизации отвергнут', not ok)

    print()
    print('TEST 5: прокси принимает TCP, но молчит → FAIL быстро')
    srv, port = start_socks5('silent')
    t0 = time.monotonic()
    ok, desc = asyncio.run(sched._probe_proxy(f'socks5://127.0.0.1:{port}', timeout=2))
    elapsed = time.monotonic() - t0
    srv.close()
    print(f'         {desc} ({elapsed:.1f}s)')
    check('молчащий прокси отвергнут', not ok)
    check('проверка быстрая (<5s)', elapsed < 5, f'{elapsed:.1f}s')

    print()
    print('TEST 6: CONNECT отклонён → FAIL')
    ok, desc = probe('connect_fail')
    print(f'         {desc}')
    check('прокси с мёртвым туннелем отвергнут', not ok)

    print()
    print('TEST 7: пустой PROXY_URL → прямое соединение')
    ok, desc = asyncio.run(sched._probe_proxy('', timeout=2))
    check('пустой прокси = ok', ok)
    check('в описании «прямое соединение»', 'прямое соединение' in desc)

    print()
    print('TEST 8: proxy_candidates() собирает PROXY_URLS + PROXY_URL')
    sched.settings.PROXY_URLS = 'socks5://a:1@1.1.1.1:1080,socks5://b:2@2.2.2.2:1080'
    sched.settings.PROXY_URL = 'socks5://c:3@3.3.3.3:1080'
    cands = sched.proxy_candidates()
    print(f'         {cands}')
    check('всего 3 кандидата', len(cands) == 3, str(cands))
    check('PROXY_URL идёт первым', cands[0] == sched.settings.PROXY_URL)

    print()
    if failures:
        print(f'FAILED: {len(failures)}')
        for f in failures:
            print(f'  - {f}')
        return 1
    print('ALL TESTS PASSED')
    return 0


if __name__ == '__main__':
    sys.exit(main())
