"""Loopback-only HTTPS CONNECT proxy for expected downloader traffic.

Resolves once, rejects non-global DNS answers, then connects to the checked
numeric IPv4 address. This is defense in depth, not a container firewall.
"""
import asyncio
import ipaddress
import re
import socket

HOST = "127.0.0.1"
PORT = 18765
URL = f"http://{HOST}:{PORT}"


async def public_ipv4(host):
    records = await asyncio.wait_for(
        asyncio.get_running_loop().getaddrinfo(host, 443, family=socket.AF_INET,
                                               type=socket.SOCK_STREAM), 10)
    ips = {ipaddress.IPv4Address(record[4][0]) for record in records}
    if not ips or any(not ip.is_global or ip.is_multicast or ip.is_reserved for ip in ips):
        raise ValueError("Non-public DNS destination")
    return str(sorted(ips)[0])


class ConnectProxy:
    def __init__(self):
        self.active = 0
        self.server = None

    async def start(self):
        self.server = await asyncio.start_server(self.handle, HOST, PORT, limit=8192)

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()

    async def handle(self, reader, writer):
        remote_writer = None
        counted = False
        tasks = []
        connected = False
        try:
            if self.active >= 12:
                raise ValueError("Too many connections")
            self.active += 1
            counted = True
            header = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 10)
            first = header.split(b"\r\n", 1)[0].decode("ascii")
            match = re.fullmatch(r"CONNECT ([A-Za-z0-9.-]{1,253}):443 HTTP/1\.[01]", first)
            if not match:
                raise ValueError("Only HTTPS CONNECT to port 443 is supported")
            ip = await public_ipv4(match.group(1))
            remote_reader, remote_writer = await asyncio.wait_for(
                asyncio.open_connection(ip, 443, family=socket.AF_INET), 15)
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            await writer.drain()
            connected = True

            async def relay(source, destination):
                while True:
                    chunk = await asyncio.wait_for(source.read(65536), 60)
                    if not chunk:
                        break
                    destination.write(chunk)
                    await asyncio.wait_for(destination.drain(), 60)

            tasks = [asyncio.create_task(relay(reader, remote_writer)),
                     asyncio.create_task(relay(remote_reader, writer))]
            await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        except (ValueError, UnicodeError, OSError, asyncio.TimeoutError,
                asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            if not connected:
                try:
                    writer.write(b"HTTP/1.1 403 Forbidden\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
                    await writer.drain()
                except OSError:
                    pass
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            if remote_writer:
                remote_writer.close()
            writer.close()
            if counted:
                self.active -= 1
