#!/usr/bin/env python3
"""
Диагностика сетевого доступа бота к Telegram API.

Запускать ВНУТРИ контейнера бота:
    docker exec -it price-sync-bot python scripts/check_telegram_net.py

Что выводит:
    1. IP-адреса всех интерфейсов контейнера (для sysadmin)
    2. IP, с которого пойдёт наружу трафик (source IP / default gateway)
    3. Публичный egress-IP, который видят снаружи (то, что блокирует firewall)
    4. Диагностика прокси: SOCKS5-handshake / HTTP-connect
    5. Реальная проверка Telegram API через прокси (getMe)

Нужен только httpx (уже в requirements.txt). Если httpx недоступен —
скрипт всё равно напечатает пункты 1-4 и честно скажет, что не смог.
"""

import asyncio
import os
import socket
import sys
from urllib.parse import urlparse

SEP = "=" * 68


def _banner(title: str) -> None:
    print()
    print(SEP)
    print(title)
    print(SEP)


def local_interfaces() -> None:
    """IP-адреса всех интерфейсов контейнера."""
    _banner("1. IP-АДРЕСА КОНТЕЙНЕРА")
    addrs = set()
    # IPv4
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            addr = info[4][0]
            addrs.add(addr)
    except Exception:
        pass
    # Через /proc — точнее для Linux-контейнера
    try:
        with open("/proc/net/fib_trie", "r", encoding="utf-8", errors="ignore") as f:
            for line in f:
                line = line.strip()
                if line.startswith("|-- ") and "/" in line:
                    ip = line.split()[1].split("/")[0]
                    if ip.count(".") == 3 and not ip.startswith("127."):
                        addrs.add(ip)
    except Exception:
        pass
    print(f"  hostname      : {socket.gethostname()}")
    print(f"  IPv4 адреса  : {', '.join(sorted(addrs)) or 'не определены'}")


def route_and_source() -> None:
    """Куда пойдёт трафик и с какого IP (source)."""
    _banner("2. МАРШРУТ И SOURCE-IP НАРУЖУ")
    try:
        with open("/proc/net/route", "r", encoding="utf-8") as f:
            lines = f.readlines()[1:]
        for line in lines:
            f = line.split()
            if len(f) < 4:
                continue
            dest = f[1]
            gateway = f[2]
            flags = f[3]
            iface = f[0]
            if flags & 0x2:  # RTF_GATEWAY
                gw = ".".join(str(int(gateway[i:i + 2], 16)) for i in range(6, -2, -2))
                if dest == "00000000":
                    print(f"  default route: через {gw} (интерфейс {iface})")
                    print(f"  → source IP для наружу: адрес интерфейса {iface}")
    except Exception as e:
        print(f"  не удалось прочитать /proc/net/route: {e}")

    try:
        out = os.popen("ip route get 1.1.1.1 2>/dev/null").read().strip()
        if out:
            print(f"  ip route get : {out}")
    except Exception:
        pass


async def public_ip(proxy_url: str) -> None:
    """Публичный egress-IP — именно его видят снаружи и он блокируется."""
    _banner("3. ПУБЛИЧНЫЙ EGRESS-IP (его видят снаружи)")
    try:
        import httpx
    except ImportError:
        print("  httpx не установлен — пропускаю")
        return
    try:
        async with httpx.AsyncClient(timeout=15.0, proxy=proxy_url or None) as client:
            r = await client.get("https://api.ipify.org")
            print(f"  через прокси   : {r.text.strip()}")
    except Exception as e:
        print(f"  через прокси   : ОШИБКА {type(e).__name__}: {e}")
    if not proxy_url:
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.get("https://api.ipify.org")
                print(f"  напрямую      : {r.text.strip()}")
        except Exception as e:
            print(f"  напрямую      : ОШИБКА {type(e).__name__}: {e}")


async def _recv_exact(reader, n: int, buf: bytearray, timeout: float) -> bytes:
    """Читает ровно n байт, остаток оставляет в buf."""
    while len(buf) < n:
        chunk = await asyncio.wait_for(reader.read(n - len(buf)), timeout=timeout)
        if not chunk:
            raise ConnectionError(f"соединение закрыто, не дослано {n - len(buf)} байт")
        buf.extend(chunk)
    out = bytes(buf[:n])
    del buf[:n]
    return out


async def probe_proxy(proxy_url: str, timeout: float = 5.0) -> bool:
    """Полный SOCKS5-handshake: приветствие → авторизация → CONNECT.

    Именно этот путь проходит httpx/socksio. Проверять только приветствие
    недостаточно: прокси может ответить на него корректно, а на авторизацию
    вернуть мусор — тогда socksio падает с «Malformed reply» и бот не
    поднимается (наблюдалось 30.11.2026).
    """
    _banner("4. ДИАГНОСТИКА ПРОКСИ")
    if not proxy_url:
        print("  PROXY_URL не задан — бот ходит напрямую.")
        print("  (в РФ api.telegram.org обычно заблокирован)")
        return True

    parsed = urlparse(proxy_url)
    scheme = (parsed.scheme or "").lower()
    host = parsed.hostname
    port = parsed.port or (1080 if scheme.startswith("socks") else 8080)
    username = parsed.username or ""
    password = parsed.password or ""
    print(f"  схема         : {scheme or '?'}")
    print(f"  хост:порт     : {host}:{port}")
    if username:
        print(f"  авторизация   : логин/пароль (логин: {username})")

    writer = None
    buf = bytearray()
    try:
        reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port), timeout=timeout
        )
        print("  TCP           : соединение установлено")
    except asyncio.TimeoutError:
        print(f"  TCP           : ОТКАЗ/ТАЙМАУТ за {timeout:.0f}с — прокси не отвечает")
        return False
    except Exception as e:
        print(f"  TCP           : ОШИБКА {type(e).__name__}: {e}")
        return False

    try:
        if not scheme.startswith("socks"):
            print("  HTTP-прокси   : TCP-коннект установлен")
            return True

        # 1. Приветствие: предлагаем no-auth и логин/пароль
        writer.write(b"\x05\x02\x00\x02")
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        reply = await _recv_exact(reader, 2, buf, timeout)
        print(f"  приветствие   : ответ {reply.hex()}  (ver={reply[0]}, метод={reply[1]})")

        if reply[0] != 0x05:
            print("  >>> ВЕРДИКТ: прокси — НЕ SOCKS5 (или сервис заменён)")
            return False

        method = reply[1]
        if method == 0xFF:
            print("  >>> ВЕРДИКТ: прокси не поддерживает ни no-auth, ни логин/пароль")
            return False

        if method == 0x02:
            if not username:
                print("  >>> ВЕРДИКТ: прокси требует логин/пароль, а в PROXY_URL нет credentials")
                return False
            u = username.encode("utf-8")
            p = password.encode("utf-8")
            writer.write(bytes([0x01, len(u)]) + u + bytes([len(p)]) + p)
            await asyncio.wait_for(writer.drain(), timeout=timeout)
            auth = await _recv_exact(reader, 2, buf, timeout)
            print(f"  авторизация   : ответ {auth.hex()}  (ver={auth[0]}, статус={auth[1]})")
            if auth[0] != 0x01:
                print("  >>> ВЕРДИКТ: НЕВЕРНЫЙ ответ на авторизацию.")
                print("      socksio требует ver=0x01 и выдаст «Malformed reply» — бот не поднимется.")
                print("      Передайте сис-админу эти байты: " + auth.hex())
                return False
            if auth[1] != 0x00:
                print("  >>> ВЕРДИКТ: авторизация отклонена — неверный логин/пароль")
                return False
            print("  авторизация   : ПРИНЯТА")
        else:
            print("  авторизация   : не требуется")

        # 2. CONNECT — проверяем, что туннель живой
        name = b"api.telegram.org"
        writer.write(b"\x05\x01\x00\x03" + bytes([len(name)]) + name + (443).to_bytes(2, "big"))
        await asyncio.wait_for(writer.drain(), timeout=timeout)
        head = await _recv_exact(reader, 4, buf, timeout)
        rep = head[1]
        atyp = head[3]
        if atyp == 0x01:
            await _recv_exact(reader, 4 + 2, buf, timeout)
        elif atyp == 0x03:
            ln = (await _recv_exact(reader, 1, buf, timeout))[0]
            await _recv_exact(reader, ln + 2, buf, timeout)
        elif atyp == 0x04:
            await _recv_exact(reader, 16 + 2, buf, timeout)
        print(f"  CONNECT       : код {rep} (0 = успех)")
        if rep != 0x00:
            print("  >>> ВЕРДИКТ: туннель не работает, CONNECT отклонён")
            return False

        print("  >>> ВЕРДИКТ: прокси РАБОЧИЙ")
        return True

    except asyncio.TimeoutError:
        print(f"  handshake     : НЕ ОТВЕТИЛ за {timeout:.0f}с (сервис завис)")
        print("  >>> ВЕРДИКТ: прокси завис")
        return False
    except ConnectionError as e:
        print(f"  handshake     : {e}")
        print("  >>> ВЕРДИКТ: прокси рвёт соединение на авторизации")
        return False
    except Exception as e:
        print(f"  handshake     : ОШИБКА {type(e).__name__}: {e}")
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


async def telegram_check(proxy_url: str) -> None:
    """Реальная проверка Telegram API через прокси."""
    _banner("5. ПРОВЕРКА TELEGRAM API (getMe)")
    token = os.getenv("BOT_TOKEN", "")
    if not token:
        print("  BOT_TOKEN не задан в окружении — пропускаю")
        return
    try:
        import httpx
    except ImportError:
        print("  httpx не установлен — пропускаю")
        return
    url = f"https://api.telegram.org/bot{token}/getMe"
    try:
        async with httpx.AsyncClient(timeout=20.0, proxy=proxy_url or None) as client:
            r = await client.get(url)
            if r.status_code == 200:
                data = r.json()
                if data.get("ok"):
                    u = data.get("result", {})
                    print(f"  ОТВЕТ         : OK — @{u.get('username')} (id={u.get('id')})")
                    print("  >>> Telegram доступен, бот может работать <<<")
                    return
                print(f"  ОТВЕТ         : HTTP 200, но ok=false: {data.get('description')}")
            else:
                print(f"  ОТВЕТ         : HTTP {r.status_code}: {r.text[:200]}")
    except Exception as e:
        print(f"  ОТВЕТ         : ОШИБКА {type(e).__name__}: {e}")
        print("  >>> Telegram недоступен с текущими настройками <<<")


async def main() -> int:
    proxy_url = os.getenv("PROXY_URL", "") or ""
    print(f"PROXY_URL = {proxy_url or '(не задан)'}")

    local_interfaces()
    route_and_source()
    await public_ip(proxy_url)
    proxy_ok = await probe_proxy(proxy_url)
    await telegram_check(proxy_url)

    _banner("ИТОГ")
    if proxy_ok:
        print("  Прокси отвечает. Если Telegram всё равно недоступен — смотрите пункт 5.")
    else:
        print("  Прокси НЕ отвечает — это и есть причина неработающего бота.")
        print("  Передайте сис-админу: адреса из пунктов 1-3 + параметры прокси из пункта 4.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(asyncio.run(main()))
    except KeyboardInterrupt:
        sys.exit(130)
