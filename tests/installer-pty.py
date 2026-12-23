"""Raw-key PTY boundary checks; no network, host config, or line-answer mocks."""
import errno
import fcntl
import os
from pathlib import Path
import pty
import re
import select
import shlex
import signal
import struct
import sys
import termios
import time
import unicodedata

ANSI = re.compile(rb'\x1b\[[0-?]*[ -/]*[@-~]')
# Every page is one write: clear screen, body, then a footer ending in Ctrl-C Cancel.
FRAME = re.compile(rb'\x1b\[H\x1b\[2J(.*?Ctrl-C Cancel\x1b\[0m)', re.DOTALL)
KEY = re.compile(rb'\x1b\[[0-9]*[A-Z~]|.', re.DOTALL)
def diagnostic(output):
    return ANSI.sub(b'', output[-7000:]).decode(errors='replace').replace('\r', '')


ENTER, DOWN, END, HOME = b'\r', b'\x1b[B', b'\x1b[F', b'\x1b[H'


class Session:
    def __init__(self, shell, directory, mode):
        self.fd, tty = pty.openpty()
        self.tty = os.ttyname(tty)
        self.pid = os.fork()
        if self.pid == 0:
            os.close(self.fd)
            os.login_tty(tty)
            os.chdir(directory)
            command = 'cat ' + shlex.quote(shell) + ' | sh'
            if mode == 'yes':
                command += ' -s -- --yes --agents codex --core-only --no-hooks'
            os.execv('/bin/sh', ['sh', '-c', command])
        os.close(tty)
        self.rows, self.columns = (16, 40) if mode == 'narrow-aggregate' else (16, 62) if mode in ('catalog', 'backpressure', 'duplicate-other') else (24, 90)
        fcntl.ioctl(self.fd, termios.TIOCSWINSZ, struct.pack('HHHH', self.rows, self.columns, 0, 0))
        self.output = b''
        self.mark = 0
        self.due = 1
        self.status = None

    def read(self):
        data = b''
        if select.select([self.fd], [], [], 0.03)[0]:
            try:
                data = os.read(self.fd, 65536)
            except OSError as error:
                if error.errno != errno.EIO:
                    raise
            self.output += data
        ended, status = os.waitpid(self.pid, os.WNOHANG) if self.status is None else (0, None)
        if ended:
            self.status = status
        return data

    def expect(self, text, timeout=12):
        """Return the first page showing text once every key sent has been painted.

        The installer repaints once per key, so the page answering N keys is the
        Nth complete frame after them. Earlier or partial frames prove nothing.
        """
        deadline = time.monotonic() + timeout
        while True:
            frames = self.frames(self.mark)
            for frame in frames[self.due - 1:]:
                if text in frame:
                    return frame
            if self.status is not None or time.monotonic() > deadline:
                raise AssertionError('Expected ' + repr(text) + ' in complete frame ' + str(self.due) + ' or later; saw ' + str(len(frames)) + '; output: ' + diagnostic(self.output))
            self.read()

    def frames(self, start=0):
        return [ANSI.sub(b'', frame).decode(errors='replace') for frame in FRAME.findall(self.output, start)]

    def frame(self):
        return (self.frames(self.mark) or [''])[-1]

    def send(self, keys):
        self.mark, self.due = len(self.output), len(KEY.findall(keys))
        os.write(self.fd, keys)

    def stall(self):
        """Leave output unread until the kernel refuses more, blocking the installer mid-burst."""
        tty = os.open(self.tty, os.O_WRONLY | os.O_NOCTTY)
        try:
            deadline, refused = time.monotonic() + 12, 0
            # A write in progress also refuses briefly; a blocked one keeps refusing.
            while refused < 3:
                assert time.monotonic() < deadline, 'Key burst never filled the PTY'
                refused = 0 if select.select([], [tty], [], 0)[1] else refused + 1
                time.sleep(0.01)
        finally:
            os.close(tty)

    def page(self, title, keys=ENTER):
        self.expect(title)
        self.send(keys)

    def finish(self, expected_success=True):
        deadline = time.monotonic() + 12
        while self.status is None and time.monotonic() < deadline:
            self.read()
        assert self.status is not None, diagnostic(self.output)
        while self.read():
            pass
        code = os.waitstatus_to_exitcode(self.status)
        assert (code == 0) == expected_success, (code, diagnostic(self.output))
        if b'\x1b[?1049h' in self.output:
            assert self.output.rfind(b'\x1b[?25h') > self.output.rfind(b'\x1b[?25l'), 'Cursor not restored'
            assert self.output.rfind(b'\x1b[?1049l') > self.output.rfind(b'\x1b[?1049h'), 'Alternate screen not restored'
            flags = termios.tcgetattr(self.fd)[3]
            assert flags & termios.ICANON and flags & termios.ECHO, 'Terminal left in raw/no-echo mode'
        # Each full page is bounded even when list content exceeds the viewport.
        for frame in self.output.split(b'\x1b[H\x1b[2J')[1:]:
            frame = frame.split(b'\x1b[?1049l')[0]
            assert len(frame.split(b'\r\n')) <= self.rows, 'Page scrolls beyond viewport'
            # CR has no width; macOS repeats it when ONLCR hits a full output queue.
            for line in ANSI.sub(b'', frame).decode(errors='replace').replace('\r', '').split('\n'):
                cells = sum(0 if unicodedata.combining(char) else 2 if unicodedata.east_asian_width(char) in ('W', 'F') else 1 for char in line)
                assert cells <= self.columns, 'Page wraps beyond terminal columns'
        assert b'\x1b[999C' not in self.output and b'\x1b]0;AGGREGATE-INJECTION' not in self.output, 'Catalog data injected terminal controls'
        return code

    def close(self):
        if self.status is None:
            try:
                os.killpg(self.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        # macOS cannot reap a child with unread output until the PTY closes.
        os.close(self.fd)
        if self.status is None:
            os.waitpid(self.pid, 0)


def core_pages(session):
    session.page('Agents', b'a' + ENTER)
    session.page('Installation scope')
    session.page('Installation method')
    session.page('Favorite packs', b'n' + ENTER)
    session.page('Individual skills', b'a' + ENTER)
    session.page('Hooks', b'n')
    session.expect('Review installation')


def progress(session, cancelled=False, external_signal=False):
    session.expect('Installing')
    active = Path(os.environ['FIXTURE_ACTIVE'])
    deadline = time.monotonic() + 8
    frames = set()
    while time.monotonic() < deadline:
        session.read()
        if active.exists() and active.read_text().isdigit():
            frame = session.frame()
            if 'elapsed' in frame and re.search(r'\d+/\d+', frame):
                frames.add(frame)
            if cancelled and frames:
                child = int(active.read_text())
                if external_signal:
                    os.kill(int(Path(os.environ['FIXTURE_INITIALIZER_PID']).read_text()), signal.SIGTERM)
                else:
                    session.send(b'\x03')
                started = time.monotonic()
                session.finish(False)
                assert time.monotonic() - started < 2, 'Active operation cancellation took more than two seconds'
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    descendant = Path(os.environ['FIXTURE_GRANDCHILD'])
                    if descendant.exists():
                        try:
                            os.kill(int(descendant.read_text()), 0)
                        except ProcessLookupError:
                            return
                        raise AssertionError('Grandchild still running after cancellation')
                    return
                raise AssertionError('Child still running after cancellation')
        if any(title in session.frame() for title in ['Installation complete', 'Installation needs attention', 'Installation failed']):
            break
        if session.status is not None:
            break
    assert len(frames) >= 2, 'Progress did not repaint while a real child was active'
    assert b'FIXTURE_CHILD_LOG_SENTINEL' not in re.split(b'Installation needs attention|Installation failed', session.output)[0], 'Child logs destroyed page layout'


def apply_filter(session, query):
    session.send(b'/' + query.encode() + ENTER)
    frame = session.expect('Filter:')
    assert 'Individual skills' in frame
    return frame


def catalog_pages(session, cancel_discovery=False, burst=False, opposite_duplicate=False):
    frame = session.expect('Agents')
    assert '2 selected' in frame
    session.send(b'n')
    assert '0 selected' in session.expect('Agents')
    session.send(ENTER)
    assert 'Select at least' in session.expect('Agents'), 'Empty agents should stay on the selector with an inline explanation'
    session.send(b'a')
    assert '2 selected' in session.expect('Agents')
    session.send(ENTER)
    session.page('Installation scope', DOWN + ENTER)
    # Browse a real existing child directory, without entering any path string.
    session.page('Project directory', DOWN + DOWN + ENTER)
    session.page('Project directory', ENTER)
    session.page('Installation method', END + ENTER)
    # Two ordinary repositories plus our own core become one catalog.
    session.page('Favorite packs', HOME + DOWN + b' ' + END + b' ' + ENTER)
    if cancel_discovery:
        session.expect('Discovering mattpocock/skills')
        started = time.monotonic()
        session.send(b'\x03')
        session.finish(False)
        assert time.monotonic() - started < 2, 'Discovery cancellation took more than two seconds'
        return
    frame = session.expect('Individual skills')
    assert '42 selected' in frame
    raw = session.output.split(b'\x1b[H\x1b[2J')[-1]
    assert b'\x1b[36mclzmj/skills/' in raw and b'\x1b[1;33mrex' in raw, 'Source and skill need distinct trusted colors'
    assert b'Core skills' not in session.output and b'Individual skills:' not in session.output
    if burst:
        session.send((DOWN + b'\x1b[A') * 80)
        session.stall()
        # Only complete frames count, so one footer dropped under backpressure fails here.
        frame = session.expect('Individual skills')
        assert 'Ctrl-C Cancel' in frame, 'Footer was dropped under real PTY backpressure'
    session.send(END)
    frame = session.expect('security-audit')
    assert '42/42' in frame and '42 selected' in frame
    session.send(HOME)
    session.expect('clzmj/skills/')
    session.send(b'\x1b[6~')
    session.expect('Individual skills')
    # The query contains n/a characters: editing must not execute shortcuts.
    assert '42 selected' in apply_filter(session, 'lesson-01')
    session.send(b'\x1b')
    session.expect('Individual skills')
    frame = apply_filter(session, 'security-audit')
    assert '42 selected' in frame
    session.send(b'n')
    assert '0 selected' in session.expect('Individual skills'), 'None must clear the whole catalog, including hidden rows'
    session.send(b'a')
    assert '42 selected' in session.expect('Individual skills'), 'All must select the whole catalog, not just the two matches'
    # Same-named skills are independently selectable by their qualified IDs.
    session.send((HOME if opposite_duplicate else END) + b' ')
    assert '41 selected' in session.expect('Individual skills')
    session.send(b'\x1b')
    assert '41 selected' in session.expect('Individual skills'), 'Clearing a filter lost hidden selections'
    session.send(ENTER)
    session.expect('Review installation')
    session.send(b'\x1b')
    assert '41 selected' in session.expect('Individual skills'), 'Review Back lost choices across sources'
    # Back from an active filter clears it first, then reaches Favorite packs.
    assert '41 selected' in apply_filter(session, 'mattpocock/skills/')
    session.send(b'\x1b')
    session.expect('Individual skills')
    session.send(b'\x1b')
    session.page('Favorite packs')
    assert '41 selected' in session.expect('Individual skills'), 'Reopening the aggregate page reset approved selections'
    session.send(ENTER)
    session.page('Review installation', b'y')
    progress(session)
    session.page('Installation complete')
    session.finish()


def exercise(shell, directory, mode):
    session = Session(shell, directory, mode)
    try:
        if mode == 'yes':
            session.finish()
            assert b'Summary:' in session.output, diagnostic(session.output)
        elif mode in ('eof', 'interrupt', 'signal', 'back-cancel'):
            session.expect('Agents')
            assert not termios.tcgetattr(session.fd)[3] & termios.ICANON, 'Selector never entered raw mode'
            if mode == 'signal':
                os.kill(int(Path(os.environ['FIXTURE_INITIALIZER_PID']).read_text()), signal.SIGTERM)
            elif mode == 'back-cancel':
                # A split arrow sequence must move rather than behave as Esc.
                os.write(session.fd, b'\x1b[')
                time.sleep(0.01)
                session.send(b'B')
                session.expect('Agents')
                session.send(b'\x1b')
                session.expect('Agents')
                session.send(b'\x03')
            else:
                session.send(b'\x04' if mode == 'eof' else b'\x03')
            session.finish(False)
        elif mode in ('catalog', 'discovery-cancel', 'backpressure', 'duplicate-other', 'narrow-aggregate'):
            catalog_pages(session, mode == 'discovery-cancel', mode == 'backpressure', mode == 'duplicate-other')
        elif mode == 'real-project':
            # One-off official Skills CLI proof uses the same raw-key driver;
            # routine tests continue to use only disposable command fixtures.
            session.page('Agents', b'a' + ENTER)
            session.page('Installation scope', DOWN + ENTER)
            session.page('Project directory')
            session.page('Installation method')
            session.page('Favorite packs', b'n' + ENTER)
            session.page('Individual skills', b'a' + ENTER)
            session.page('Review installation', b'y')
            frame = session.expect('Installation complete', timeout=60)
            assert 'Changed path:' not in frame, 'Interactive success should show a concise result'
            if os.environ.get('FIXTURE_CAPTURE_COMPLETION'):
                print('Official CLI completion frame:\n' + frame)
            session.send(ENTER)
            session.finish()
        else:
            core_pages(session)
            session.send(b'n' if mode == 'reject' else b'y')
            if mode == 'reject':
                session.page('Installation cancelled')
                session.finish()
            else:
                progress(session, mode in ('progress-cancel', 'tree-cancel', 'stubborn-tree-cancel', 'signal-tree'), mode == 'signal-tree')
                if mode not in ('progress-cancel', 'tree-cancel', 'stubborn-tree-cancel', 'signal-tree'):
                    session.page('Installation failed' if mode == 'failure' else 'Installation complete')
                    session.finish(mode != 'failure')
        print('PTY scenario passed: ' + mode)
    finally:
        session.close()
        # Clean only PIDs explicitly recorded by this disposable fixture, even
        # when the test exposed an unreaped descendant holding inherited pipes.
        for variable in ['FIXTURE_ACTIVE', 'FIXTURE_GRANDCHILD']:
            marker = Path(os.environ[variable])
            if marker.exists() and marker.read_text().isdigit():
                try:
                    os.kill(int(marker.read_text()), signal.SIGKILL)
                except ProcessLookupError:
                    pass


exercise(sys.argv[1], sys.argv[2], sys.argv[3])
