"""Per-unit PTY owner. Standard library only: installed read-only in the Supervisor image.

No network listener, disk transcript, interactive input, or signal on viewer disconnect.
The direct child remains waitable (even if it exits immediately) until its exit is acknowledged.
"""
import argparse
import array
import asyncio
import base64
import ctypes
import errno
import fcntl
import json
import os
from pathlib import Path
import signal
import pty
import socket
import struct
import termios

TAIL_BYTES = 48 * 1024
PACKET_BYTES = 70 * 1024


def start_ticks(pid):
    # comm is parenthesized and can contain spaces or right parentheses.
    return int(Path(f'/proc/{pid}/stat').read_bytes().rsplit(b')', 1)[1].split()[19])


def peer(sock):
    return struct.unpack('3i', sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12))[:2]


async def own(path, run_id, argv, cwd, environment, broker_uid):
    # Prevent same-uid child inspection of console memory or its PTY master via /proc.
    if ctypes.CDLL(None, use_errno=True).prctl(4, 0, 0, 0, 0) != 0:  # PR_SET_DUMPABLE
        raise OSError(ctypes.get_errno(), 'console isolation unavailable')
    listener = socket.socket(socket.AF_UNIX, socket.SOCK_SEQPACKET)
    listener.bind(str(path)); listener.listen(4); listener.setblocking(False)
    pid, master = pty.fork()
    if pid == 0:
        try:
            os.chdir(cwd)
            os.closerange(3, os.sysconf('SC_OPEN_MAX'))
            os.execve(argv[0], argv, environment)
        except (OSError, ValueError):
            os._exit(126)
    boot = Path('/proc/sys/kernel/random/boot_id').read_text().strip()
    identity = dict(run_id=run_id, pid=pid, boot_id=boot, start_ticks=start_ticks(pid))
    loop = asyncio.get_running_loop()
    tail = bytearray()
    offset = 0
    os.set_blocking(master, False)
    def drain():
        nonlocal offset
        try:
            data = os.read(master, 16384)
        except BlockingIOError:
            return
        except OSError as exc:
            if exc.errno != errno.EIO:
                raise
            data = b''
        if data:
            offset += len(data)
            tail.extend(data)
            del tail[:max(0, len(tail) - TAIL_BYTES)]
        else:
            loop.remove_reader(master)
    loop.add_reader(master, drain)
    try:
        while True:
            conn, _ = await loop.sock_accept(listener)
            with conn:
                if peer(conn)[1] != broker_uid:
                    continue
                try:
                    cmd = await asyncio.wait_for(loop.sock_recv(conn, 64), 1)
                    status = os.waitid(os.P_PID, pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
                    code = None if status is None else (status.si_status if status.si_code == os.CLD_EXITED else -status.si_status)
                    reply = dict(identity, exit_code=code, offset=offset)
                    if cmd == b'tail':
                        reply['tail'] = base64.b64encode(tail).decode('ascii')
                    elif cmd.startswith(b'size '):
                        if code is not None:
                            continue
                        _, rows, cols = cmd.split()
                        if not (1 <= int(rows) <= 65535 and 1 <= int(cols) <= 65535):
                            continue
                        fcntl.ioctl(master, termios.TIOCSWINSZ, array.array('H', [int(rows), int(cols), 0, 0]))
                    elif cmd == b'stop':
                        # Fallback on kernels without pidfds. Only this parent reaps this child.
                        if code is None:
                            os.kill(pid, signal.SIGTERM)
                    elif cmd == b'retire' and code is not None:
                        try:
                            await loop.sock_sendall(conn, b'{}')
                        finally:
                            os.waitpid(pid, 0)
                            listener.close()
                        return
                    elif cmd != b'identity':
                        continue
                    await asyncio.wait_for(loop.sock_sendall(conn, json.dumps(reply).encode()), 1)
                except (ConnectionError, TimeoutError, ValueError):
                    if listener.fileno() < 0:
                        return
                    continue
    finally:
        loop.remove_reader(master)
        os.close(master)
        listener.close()
        path.unlink(missing_ok=True)


def main():
    p = argparse.ArgumentParser()
    p.add_argument('run_id'); p.add_argument('controller'); p.add_argument('harness', choices=('claude', 'codex'))
    p.add_argument('args', nargs=argparse.REMAINDER)
    args = p.parse_args()
    if os.getuid() == 0 or os.getuid() != os.geteuid():
        raise SystemExit('dedicated unprivileged unit account required')
    directory = Path(os.environ['RUNTIME_DIRECTORY'])
    home = Path('/tmp/supervisor-home'); home.mkdir(mode=0o700)
    env = {'PATH': '/usr/local/bin:/usr/bin:/bin', 'HOME': str(home), 'TERM': 'xterm-256color',
           'LANG': 'C.UTF-8', 'SYNTH_CITY_SUPERVISOR_RUN_ID': args.run_id, 'SYNTH_CITY_URL': args.controller,
           'CREDENTIALS_DIRECTORY': os.environ['CREDENTIALS_DIRECTORY']}
    os.umask(0o077)
    asyncio.run(own(directory / 'console', args.run_id, [f'/usr/local/bin/{args.harness}', *args.args],
                    '/workspace', env, broker_uid=0))


if __name__ == '__main__':
    main()
