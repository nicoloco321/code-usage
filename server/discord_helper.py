#!/usr/bin/env python3
"""Discord for the display's Discord screen: your alerts, your server's
messages, and who's talking in your voice channel.

It runs on the computer with Discord (Mac, Windows or Linux; Python 3.8+,
nothing to install) and talks to the Discord app there over Discord's local
RPC, the way Discord's own StreamKit overlays do: a pipe the app opens on
this computer. What it hears it posts to the display's Discord screen
(POST /discord/state) the moment it changes, and every 10 s regardless.
The display's answer carries the screen's settings: which server to show
while you're not in a voice channel, and which of its text channels.

Discord only talks to an app it knows, so the first time it asks for one
of your own (see SETUP below), keeps its ID and secret, and Discord's tokens,
in ~/.config/claude-display/discord.json (%APPDATA%\\claude-display\\discord.json
on Windows), and Discord asks you, once, to Authorize it.

On Windows the tray helper (windows/claude_tray.py) runs this itself, with
DiscordHelper below, whenever the display has a Discord screen: set the app
up from its menu. Elsewhere, or to try it out:

    python3 server/discord_helper.py --host 192.168.1.42
    python3 server/discord_helper.py              # again: same display as last time
    python3 server/discord_helper.py --setup      # type in a new Client ID and Secret
    python3 server/discord_helper.py --dump       # print what it would send, send nothing
    python3 server/discord_helper.py --forget     # sign out: forget Discord's tokens

Discord lets an app it hasn't approved use this only for its own developers:
the app is yours, so that's you.
"""

import argparse
import datetime
import getpass
import json
import logging
import os
import re
import select
import socket
import struct
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections import deque

log = logging.getLogger("discord")

TOKEN_URL = "https://discord.com/api/oauth2/token"
REDIRECT = "http://localhost"
SCOPES = ["rpc", "identify", "rpc.voice.read", "rpc.notifications.read", "messages.read"]
OPTIONAL = ["messages.read", "rpc.notifications.read"]  # asked for, but it carries on without
USER_AGENT = "claude-display-discord-helper/1.0"
CONFIG_DIR = (os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "claude-display")
              if os.name == "nt" else os.path.expanduser("~/.config/claude-display"))
CONFIG = os.path.join(CONFIG_DIR, "discord.json")
HELPER = "windows" if os.name == "nt" else "mac" if sys.platform == "darwin" else "linux"
PORTAL = "https://discord.com/developers/applications"
SETUP = f"""Discord only talks to an app it knows. Make one, in a minute:

  1. Go to {PORTAL} and press New Application
     (call it anything, say "Desk display").
  2. Open OAuth2. Copy the Client ID. Press Reset Secret and copy the Client Secret.
  3. Still in OAuth2, under Redirects, add  http://localhost  and Save Changes.

Then paste the two here. Discord asks you once, in its own window, to Authorize it."""
# What to do when Discord needs you, as the screen's note says it (48 characters at most):
# the command line's way, and the tray's.
HINTS = {
    "cli": {"id": "check the Client ID: --setup", "secret": "check the Client Secret: --setup",
            "denied": "you said no in Discord: run me again", "timeout": "no answer in Discord: run me again",
            "redirect": "add http://localhost to the app's Redirects"},
    "tray": {"id": "check the Client ID: the tray's Set up Discord", "secret": "check the Secret: the tray's Set up Discord",
             "denied": "you said no in Discord: Sign in, in the tray", "timeout": "no answer in Discord: Sign in, in the tray",
             "redirect": "add http://localhost to the app's Redirects"},
}
QUIET = ("off", "setup", "signed_out")  # phases in which nothing goes to the display

HEARTBEAT = 10       # s: the state goes to the display at least this often
PUSH_GAP = 0.15      # s: and at most this often (talking starts and stops quickly)
AUTHORIZE_SECS = 300  # s Discord's Authorize window waits for you
RETRY_SECS = 5       # s between looks for Discord while it isn't running
MAX_MESSAGES, MAX_ALERTS, MAX_CHANNELS, MAX_MEMBERS = 40, 20, 40, 30
MAX_BODY = 60000     # bytes: the display takes up to 64 KB
TEXT_CHANNELS = (0, 5)    # text and announcement channels
CHAT_MESSAGES = (0, 19, 20)  # a message, a reply, a slash command's answer
VOICE_EVENTS = ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE", "VOICE_STATE_DELETE", "SPEAKING_START",
                "SPEAKING_STOP")
MESSAGE_EVENTS = ("MESSAGE_CREATE", "MESSAGE_UPDATE", "MESSAGE_DELETE")

HANDSHAKE, FRAME, CLOSE, PING, PONG = 0, 1, 2, 3, 4


class Closed(Exception):
    """Discord isn't running, or went away."""


class RPCError(Exception):
    """Discord said no: its message, and its code."""

    def __init__(self, message, code=None):
        super().__init__(message or "an error")
        self.code = code


class OAuthError(Exception):
    """Discord's token endpoint said no."""


class NeedsYou(Exception):
    """Trying again won't help until you do something: the kind of thing
    ("id", "secret", "denied", "timeout" or "redirect"), and Discord's word."""

    def __init__(self, kind, why):
        super().__init__(why)
        self.kind = kind


# ---------------------------------------------------------------- settings

_config_lock = threading.Lock()


def has_app(cfg):
    return bool(cfg.get("client_id") and cfg.get("client_secret"))


def update_config(**changes):
    """Change some of discord.json's keys (None takes one out), leaving the
    rest as they are on disk: the tray's menu and the helper both write it."""
    with _config_lock:
        cfg = load_config()
        for key, value in changes.items():
            if value is None:
                cfg.pop(key, None)
            else:
                cfg[key] = value
        save_config(cfg)
        return cfg


def load_config():
    try:
        with open(CONFIG, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_config(cfg):
    os.makedirs(CONFIG_DIR, exist_ok=True)
    tmp = CONFIG + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    if os.name != "nt":
        os.chmod(tmp, 0o600)  # (the client secret and Discord's tokens are in it)
    os.replace(tmp, CONFIG)


# ---------------------------------------------------------------- Discord's pipe

class Pipe:
    """Discord's IPC: frames of (opcode, length, JSON), little-endian, over a
    Unix socket - or a named pipe on Windows, which this polls (a blocking
    read there would hold up every write on the same handle)."""

    def __init__(self):
        self.sock = self.file = self.handle = None
        self.buf = b""

    @staticmethod
    def paths():
        if os.name == "nt":
            return [rf"\\?\pipe\discord-ipc-{i}" for i in range(10)]
        out = []
        for d in [os.environ.get(k) for k in ("XDG_RUNTIME_DIR", "TMPDIR", "TMP", "TEMP")] + ["/tmp"]:
            if not d:
                continue
            # (Flatpak's and Snap's Discord put theirs a folder further in)
            for sub in ("", "app/com.discordapp.Discord", "snap.discord", ".flatpak/com.discordapp.Discord/xdg-run"):
                out += [os.path.join(d, sub, f"discord-ipc-{i}") for i in range(10)]
        return list(dict.fromkeys(out))

    def open(self):
        for path in self.paths():
            try:
                if os.name == "nt":
                    import msvcrt
                    self.file = open(path, "r+b", buffering=0)
                    self.handle = msvcrt.get_osfhandle(self.file.fileno())
                else:
                    if not os.path.exists(path):
                        continue
                    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                    s.settimeout(5)
                    try:
                        s.connect(path)
                    except OSError:
                        s.close()
                        raise
                    self.sock = s
                log.debug("discord: connected at %s", path)
                return
            except OSError:
                continue
        raise Closed("Discord isn't running")

    def close(self):
        for thing in (self.sock, self.file):
            try:
                if thing:
                    thing.close()
            except OSError:
                pass
        self.sock = self.file = self.handle = None
        self.buf = b""

    def send(self, op, payload):
        data = json.dumps(payload).encode("utf-8")
        frame = struct.pack("<II", op, len(data)) + data
        try:
            if self.sock:
                self.sock.sendall(frame)
            else:
                view = memoryview(frame)
                while view:
                    n = self.file.write(view)
                    view = view[n or 0:]
        except OSError as e:
            raise Closed(f"Discord went away ({e})") from None

    def read(self, timeout):
        """The next frame, (op, data), waiting up to `timeout` s; None if none came."""
        deadline = time.monotonic() + timeout
        while True:
            frame = self._frame()
            if frame:
                return frame
            left = deadline - time.monotonic()
            if left <= 0:
                return None
            self._fill(left)

    def _frame(self):
        if len(self.buf) < 8:
            return None
        op, n = struct.unpack("<II", self.buf[:8])
        if len(self.buf) < 8 + n:
            return None
        body, self.buf = self.buf[8:8 + n], self.buf[8 + n:]
        try:
            return op, (json.loads(body.decode("utf-8")) if body else {})
        except ValueError:
            return op, {}

    def _fill(self, wait):
        try:
            if self.sock:
                ready, _, _ = select.select([self.sock], [], [], wait)
                if ready:
                    chunk = self.sock.recv(65536)
                    if not chunk:
                        raise Closed("Discord closed")
                    self.buf += chunk
                return
            end = time.monotonic() + wait
            while True:
                n = self._waiting()
                if n:
                    self.buf += self.file.read(n)
                    return
                if time.monotonic() >= end:
                    return
                time.sleep(min(0.02, max(0.0, end - time.monotonic())))
        except OSError as e:
            raise Closed(f"Discord went away ({e})") from None

    def _waiting(self):
        """Windows: the bytes waiting in the pipe."""
        import ctypes
        avail = ctypes.c_ulong(0)
        if not ctypes.windll.kernel32.PeekNamedPipe(ctypes.c_void_p(self.handle), None, 0, None,
                                                    ctypes.byref(avail), None):
            raise Closed("Discord closed")
        return avail.value


class RPC:
    """Discord's local RPC: commands, their answers, and the events in between.
    Setting `halt` drops it: whatever's waiting on Discord raises Closed."""

    def __init__(self, client_id, halt=None):
        self.client_id = client_id
        self.halt = halt or threading.Event()
        self.pipe = Pipe()
        self.events = deque()  # dispatches that came while waiting for an answer

    def connect(self):
        self.pipe.open()
        self.pipe.send(HANDSHAKE, {"v": 1, "client_id": self.client_id})
        while True:
            frame = self.read(10)
            if frame is None:
                raise Closed("Discord didn't answer")
            op, data = self._check(*frame)
            if data.get("evt") == "READY":
                return data.get("data") or {}

    def close(self):
        self.pipe.close()

    def read(self, timeout):
        """The pipe's next frame, a half second at a time, so a halt is heard."""
        deadline = time.monotonic() + timeout
        while True:
            if self.halt.is_set():
                raise Closed("stopped")
            left = deadline - time.monotonic()
            frame = self.pipe.read(max(0.0, min(0.5, left)))
            if frame is not None or left <= 0.5:
                return frame

    def _check(self, op, data):
        if op == CLOSE:
            raise RPCError(data.get("message") or "Discord closed the connection", data.get("code"))
        if op == PING:
            self.pipe.send(PONG, data)
        if data.get("evt") == "ERROR" and not data.get("nonce"):
            raise RPCError((data.get("data") or {}).get("message"), (data.get("data") or {}).get("code"))
        return op, data

    def call(self, cmd, args=None, evt=None, timeout=10.0):
        nonce = uuid.uuid4().hex
        msg = {"cmd": cmd, "args": args or {}, "nonce": nonce}
        if evt:
            msg["evt"] = evt
        self.pipe.send(FRAME, msg)
        deadline = time.monotonic() + timeout
        while True:
            frame = self.read(max(0.0, deadline - time.monotonic()))
            if frame is None:
                raise RPCError(f"no answer to {cmd}")
            op, data = self._check(*frame)
            if data.get("nonce") == nonce:
                if data.get("evt") == "ERROR":
                    err = data.get("data") or {}
                    raise RPCError(err.get("message"), err.get("code"))
                return data.get("data")
            if data.get("cmd") == "DISPATCH":
                self.events.append(data)

    def subscribe(self, evt, args=None):
        self.call("SUBSCRIBE", args, evt=evt)

    def unsubscribe(self, evt, args=None):
        try:
            self.call("UNSUBSCRIBE", args, evt=evt)
        except RPCError as e:
            log.debug("discord: unsubscribe %s: %s", evt, e)

    def next_event(self, timeout):
        if self.events:
            return self.events.popleft()
        frame = self.read(timeout)
        if frame is None:
            return None
        op, data = self._check(*frame)
        return data if data.get("cmd") == "DISPATCH" else None


# ---------------------------------------------------------------- signing in

def token_request(fields):
    req = urllib.request.Request(TOKEN_URL, data=urllib.parse.urlencode(fields).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded",
                                          "User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            tok = json.loads(r.read())
    except urllib.error.HTTPError as e:
        try:
            err = json.loads(e.read())
            why = err.get("error_description") or err.get("error") or str(e)
        except ValueError:
            why = str(e)
        raise OAuthError(why) from None
    except (OSError, ValueError) as e:
        raise OAuthError(f"couldn't reach Discord: {e}") from None
    tok["expires_at"] = time.time() + float(tok.get("expires_in") or 604800)
    return tok


def exchange(cfg, code):
    return token_request({"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                          "grant_type": "authorization_code", "code": code, "redirect_uri": REDIRECT})


def refresh(cfg, tok):
    return token_request({"client_id": cfg["client_id"], "client_secret": cfg["client_secret"],
                          "grant_type": "refresh_token", "refresh_token": tok["refresh_token"]})


def sign_in(rpc, cfg, say):
    """Discord's AUTHENTICATE answer: with the tokens we have (refreshed if
    they're old), or else after you Authorize this app in Discord."""
    tok = cfg.get("token") or {}
    if tok.get("access_token") and tok.get("expires_at", 0) - time.time() < 86400 and tok.get("refresh_token"):
        try:
            tok = cfg["token"] = refresh(cfg, tok)
            update_config(token=tok)
            log.info("discord: refreshed the sign-in")
        except OAuthError as e:
            log.info("discord: couldn't refresh the sign-in (%s): asking again", e)
            tok = {}
    if tok.get("access_token"):
        try:
            return rpc.call("AUTHENTICATE", {"access_token": tok["access_token"]})
        except RPCError as e:
            log.info("discord: the saved sign-in didn't work (%s): asking again", e)
    scopes = list(SCOPES)
    while True:
        say("authorize", "press Authorize in Discord")
        log.info("discord: Discord is asking you to Authorize this app - look for its window")
        try:
            code = rpc.call("AUTHORIZE", {"client_id": cfg["client_id"], "scopes": scopes},
                            timeout=AUTHORIZE_SECS)["code"]
            break
        except RPCError as e:
            optional = [s for s in scopes if s in OPTIONAL]
            if "scope" in str(e).lower() and optional:
                log.info("discord: Discord won't give this app %s (%s): trying without", optional[0], e)
                scopes.remove(optional[0])
                continue
            if "denied" in str(e).lower():
                raise NeedsYou("denied", str(e)) from None
            if str(e).startswith("no answer"):  # (Discord's window waited AUTHORIZE_SECS for you)
                raise NeedsYou("timeout", str(e)) from None
            raise
    try:
        tok = cfg["token"] = exchange(cfg, code)
    except OAuthError as e:
        why = str(e).lower()
        if "client" in why or "redirect" in why:
            raise NeedsYou("secret" if "client" in why else "redirect", str(e)) from None
        raise
    update_config(token=tok)
    log.info("discord: signed in")
    return rpc.call("AUTHENTICATE", {"access_token": tok["access_token"]})


# ---------------------------------------------------------------- what's said

MENTION = re.compile(r"<@!?(\d+)>")
ROLE = re.compile(r"<@&\d+>")
CHANNEL = re.compile(r"<#(\d+)>")
EMOJI = re.compile(r"<a?:(\w+):\d+>")
STAMP = re.compile(r"<t:(-?\d+)(?::[tTdDfFR])?>")
SPOILER = re.compile(r"\|\|(.+?)\|\|", re.S)
MARKS = re.compile(r"\*\*|__|~~|```|`")
COLOR = re.compile(r"#[0-9a-fA-F]{6}")


def person(user, nick=None):
    user = user if isinstance(user, dict) else {}
    return nick or user.get("global_name") or user.get("username") or "someone"


def when(stamp):
    try:
        return datetime.datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return time.time()


def plain(msg, names):
    """A message's text as the screen shows it: mentions by name, custom emoji
    as :name:, spoilers hidden, attachments as [image] / [file]."""
    people = {u.get("id"): person(u) for u in msg.get("mentions") or [] if isinstance(u, dict)}
    s = msg.get("content") or ""
    s = MENTION.sub(lambda m: "@" + people.get(m.group(1), "someone"), s)
    s = ROLE.sub("@role", s)
    s = CHANNEL.sub(lambda m: "#" + names.get(m.group(1), "channel"), s)
    s = EMOJI.sub(r":\1:", s)
    s = STAMP.sub(lambda m: time.strftime("%b %d %H:%M", time.localtime(int(m.group(1)))), s)
    s = SPOILER.sub("(spoiler)", s)
    s = " ".join(MARKS.sub("", s).split())
    extra = []
    for a in msg.get("attachments") or []:
        kind = str(a.get("content_type") or a.get("filename") or "")
        extra.append("[image]" if kind.startswith("image") or re.search(r"\.(png|jpe?g|gif|webp)$", kind, re.I)
                     else "[video]" if kind.startswith("video") else "[file]")
    if msg.get("sticker_items") or msg.get("stickers"):
        extra.append("[sticker]")
    if not s and msg.get("embeds"):
        e = msg["embeds"][0] if isinstance(msg["embeds"][0], dict) else {}
        s = " ".join(str(e.get("title") or e.get("description") or "[embed]").split())
    return (" ".join([s] + extra).strip() or "...")[:300]


# ---------------------------------------------------------------- what's said, as Discord draws it
#
# "rich": a message's text as blocks, each {"k": kind, "s": spans}, for the
# screen to draw the way Discord does:
#   kind  "p" text, "h1" "h2" "h3" headings, "sub" small grey (-#), "li" a list
#         item ("n": its bullet or number, "lv": how deep), "code" a code
#         block, "embed" a bot's card ("c": its colour); "q": 1 if quoted (>)
#   span  {"t": text} with any of "b" bold, "i" italic, "u" underlined,
#         "x" struck through, "c" code, "p" spoiler, "m" a mention, "l" a
#         link, "d" a timestamp; or {"e": id, "n": ":name:", "a": 1 if it
#         moves} for a server's own emoji
# "media": what's pictured under it, {"k": "gif" | "img" | "video" | "file",
#   "u": where it is, "w", "h": its size, "n": a file's name, "v": 1 for a
#   play button, "s": 1 to keep it hidden: a spoiler, or what Discord marks
#   explicit}
# Discord's own message text stays in "text", for screens that predate these.

RICH_CHARS = 700     # characters of a message's text sent with its styling
MAX_MEDIA = 4
MAX_GIF_BYTES = 8_000_000  # a bigger GIF goes as its first frame, from Discord's media proxy

FENCE = re.compile(r"```(?:[\w+#.-]*\n)?([\s\S]*?)```")
HEADING = re.compile(r"(#{1,3}) +(\S.*)$")
SUBTEXT = re.compile(r"-# +(\S.*)$")
LISTED = re.compile(r"( *)([-*]|\d{1,3}\.) +(\S.*)$")
INLINE = (  # tried in order at each point of the text: simple-markdown's rules, Discord's way
    ("escape", re.compile(r"\\([^0-9A-Za-z\s])")),
    ("code", re.compile(r"(`+)([\s\S]*?[^`])\1(?!`)")),
    ("emoji", re.compile(r"<(a?):(\w{2,32}):(\d{15,25})>")),
    ("user", re.compile(r"<@!?(\d+)>")),
    ("role", re.compile(r"<@&(\d+)>")),
    ("channel", re.compile(r"<#(\d+)>")),
    ("command", re.compile(r"</([\w -]{1,32}):\d+>")),
    ("time", re.compile(r"<t:(-?\d{1,13})(?::([tTdDfFR]))?>")),
    ("everyone", re.compile(r"@(everyone|here)\b")),
    ("masked", re.compile(r"\[([^\[\]\n]+)\]\(<?(https?://[^\s()<>]+)>?\)")),
    ("angle", re.compile(r"<(https?://[^\s>]+)>")),
    ("url", re.compile(r"https?://[^\s<]+[^<.,:;\"')\]\s]")),
    ("spoiler", re.compile(r"\|\|([\s\S]+?)\|\|")),
    ("strong", re.compile(r"\*\*([\s\S]+?)\*\*(?!\*)")),
    ("u", re.compile(r"__([\s\S]+?)__(?!_)")),
    ("em", re.compile(r"\*(?=\S)((?:\*\*|\\[\s\S]|\s+(?:\\[\s\S]|[^\s*\\]|\*\*)|[^\s*\\])+?)\*(?!\*)"
                      r"|(?<!\w)_((?:__|\\[\s\S]|[^\\_])+?)_(?!\w)")),
    ("strike", re.compile(r"~~([\s\S]+?)~~")),
)
WRAPS = {"spoiler": "p", "strong": "b", "u": "u", "em": "i", "strike": "x"}
SPECIAL = re.compile(r"[\\`<@\[|*_~]|https?://")


def stamp(secs, style):
    """A <t:...> timestamp as Discord shows it, in this computer's time."""
    t = time.localtime(secs)
    clock = time.strftime("%I:%M %p", t).lstrip("0")
    if style == "R":
        ago = time.time() - secs
        n, unit = next(((int(abs(ago) // s), u) for s, u in ((31536000, "year"), (2592000, "month"), (86400, "day"),
                                                              (3600, "hour"), (60, "minute"), (1, "second"))
                        if abs(ago) >= s), (0, "second"))
        words = f"{n} {unit}{'' if n == 1 else 's'}"
        return f"{words} ago" if ago >= 0 else f"in {words}"
    day = f"{time.strftime('%B', t)} {t.tm_mday}, {t.tm_year}"
    return {"t": clock, "T": time.strftime("%I:%M:%S %p", t).lstrip("0"),
            "d": f"{t.tm_mon}/{t.tm_mday}/{t.tm_year}", "D": day,
            "F": f"{time.strftime('%A', t)}, {day} {clock}"}.get(style, f"{day} {clock}")


class Rich:
    """A message's text cut into Discord's blocks and spans (see above)."""

    def __init__(self, msg, names):
        self.names = names
        self.people = {u.get("id"): person(u) for u in msg.get("mentions") or [] if isinstance(u, dict)}
        self.left = RICH_CHARS

    def blocks(self, content):
        out, pos = [], 0
        for m in FENCE.finditer(content):
            self.text_blocks(content[pos:m.start()], out)
            code = m.group(1).strip("\n").replace("\t", "    ")
            if code.strip() and self.left > 0:
                self.left -= len(code)
                out.append({"k": "code", "s": [{"t": code[:max(40, len(code) + self.left)]}]})
            pos = m.end()
        self.text_blocks(content[pos:], out)
        return [b for b in out if b["s"]]

    def text_blocks(self, part, out):
        rest_quoted, para = False, None  # para: (quoted, [lines]), the paragraph being gathered

        def flush():
            if para and "".join(para[1]).strip():
                text = re.sub(r"\n{3,}", "\n\n", "\n".join(para[1]).strip("\n"))
                out.append(self.block("p", text, para[0]))

        for line in part.split("\n"):
            quoted = rest_quoted
            if not quoted:
                if line.startswith(">>> "):
                    quoted = rest_quoted = True
                    line = line[4:]
                elif line.startswith("> ") or line == ">":
                    quoted, line = True, line[2:]
            heading, sub, item = HEADING.match(line), SUBTEXT.match(line), LISTED.match(line)
            if heading or sub or item:
                flush()
                para = None
                if heading:
                    out.append(self.block(f"h{len(heading.group(1))}", heading.group(2), quoted))
                elif sub:
                    out.append(self.block("sub", sub.group(1), quoted))
                else:
                    mark = "•" if item.group(2) in "-*" else item.group(2)
                    out.append(dict(self.block("li", item.group(3), quoted), n=mark,
                                    lv=min(len(item.group(1)) // 2, 2)))
            elif para and para[0] == quoted:
                para[1].append(line)
            else:
                flush()
                para = (quoted, [line])
        flush()

    def block(self, kind, text, quoted=False):
        spans = []
        self.inline(text, frozenset(), spans)
        out = {"k": kind, "s": spans}
        if quoted:
            out["q"] = 1
        return out

    def add(self, spans, text, flags):
        if not text or self.left <= 0:
            return
        if len(text) > self.left:
            text = text[:self.left].rstrip() + "…"
        self.left -= len(text)
        last = spans[-1] if spans else None
        if last and "t" in last and set(last) - {"t"} == flags:
            last["t"] += text
        else:
            spans.append({"t": text, **{f: 1 for f in sorted(flags)}})

    def inline(self, s, flags, spans):
        i = 0
        while i < len(s) and self.left > 0:
            for name, rx in INLINE:
                m = rx.match(s, i)
                if m:
                    break
            else:
                nxt = SPECIAL.search(s, i + 1)
                j = nxt.start() if nxt else len(s)
                self.add(spans, s[i:j], flags)
                i = j
                continue
            i = m.end()
            if name in WRAPS:
                self.inline(next(g for g in m.groups() if g is not None), flags | {WRAPS[name]}, spans)
            elif name == "escape":
                self.add(spans, m.group(1), flags)
            elif name == "code":
                self.add(spans, m.group(2).replace("\n", " "), flags | {"c"})
            elif name == "emoji":
                self.left -= 2
                spans.append({"e": m.group(3), "n": f":{m.group(2)}:", **({"a": 1} if m.group(1) else {})})
            elif name == "user":
                self.add(spans, "@" + self.people.get(m.group(1), "someone"), flags | {"m"})
            elif name == "role":
                self.add(spans, "@role", flags | {"m"})
            elif name == "channel":
                self.add(spans, "#" + (self.names.get(m.group(1)) or "channel"), flags | {"m"})
            elif name == "command":
                self.add(spans, "/" + m.group(1), flags | {"m"})
            elif name == "time":
                self.add(spans, stamp(int(m.group(1)), m.group(2) or "f"), flags | {"d"})
            elif name == "everyone":
                self.add(spans, "@" + m.group(1), flags | {"m"})
            elif name == "masked":
                self.add(spans, m.group(1), flags | {"l"})
            else:  # a link: as it's written
                self.add(spans, m.group(1) if name == "angle" else m.group(0), flags | {"l"})


def embed_block(e, names):
    """A bot's card: its title, then what it says (Discord's markdown), then its fields."""
    r = Rich({}, names)
    spans = []
    title = " ".join(str(e.get("title") or (e.get("author") or {}).get("name") or "").split())
    if title:
        r.add(spans, title[:120], frozenset({"b", "l"} if e.get("url") and e.get("title") else {"b"}))
    lines = [str(e.get("description") or "")] + [f"**{f.get('name') or ''}** {f.get('value') or ''}"
                                                 for f in (e.get("fields") or [])[:3] if isinstance(f, dict)]
    for text in lines:
        text = text.strip()
        if text and r.left > 0:
            if spans:
                r.add(spans, "\n", frozenset())
            r.inline(text, frozenset(), spans)
    color = e.get("color")
    out = {"k": "embed", "s": spans}
    if isinstance(color, int):
        out["c"] = f"#{color & 0xFFFFFF:06x}"
    return out if spans else None


def rich(msg, names):
    """The message's text, as blocks of styled spans (see above); [] if it has none."""
    content = msg.get("content") or ""
    # (a message that's only a GIF's or a picture's link shows the picture alone, as in Discord)
    pictured = {e.get("url") for e in msg.get("embeds") or [] if isinstance(e, dict) and
                (e.get("type") in ("gifv", "image") or e.get("type") == "video" and not e.get("title"))}
    blocks = [] if content.strip() in pictured else Rich(msg, names).blocks(content)
    for e in msg.get("embeds") or []:
        if isinstance(e, dict) and e.get("type") not in ("gifv", "image") and len(blocks) < 12:
            card = embed_block(e, names)
            if card:
                blocks.append(card)
    return blocks


IMAGE_NAME = re.compile(r"\.(png|jpe?g|gif|webp)$", re.I)
VIDEO_NAME = re.compile(r"\.(mp4|mov|webm|m4v)$", re.I)


def sized(thing):
    thing = thing if isinstance(thing, dict) else {}
    return {"w": int(thing.get("width") or 0), "h": int(thing.get("height") or 0)}


def gif_of(e):
    """A GIF service's link (Tenor, GIPHY) -> its small GIF, or None. Discord
    sends their GIFs as videos, with a still picture."""
    for key in ("thumbnail", "video"):
        url = (e.get(key) or {}).get("url") or ""
        m = re.match(r"https://media\.tenor\.com/([\w-]+)/([\w.%-]+?)\.\w+$", url)
        if m and len(m.group(1)) > 5:  # (its last five letters say which version: AAAAM is "tinygif")
            return f"https://media.tenor.com/{m.group(1)[:-5]}AAAAM/{m.group(2)}.gif"
        m = re.match(r"https://(?:media\d?|i)\.giphy\.com/media/(?:v1\.[\w-]+/)?(\w+)/", url)
        if m:
            return f"https://media.giphy.com/media/{m.group(1)}/200w.gif"
    return None


EXPLICIT = 1 << 4  # an attachment's or embedded picture's flag: Discord found it explicit
SPOILED = 1 << 3   # an attachment's: marked a spoiler


def media_of(msg):
    """What's pictured in a message: its GIFs and pictures, a video's still,
    a file's name (see above)."""
    out = []
    hidden = " ".join(re.findall(r"\|\|([\s\S]+?)\|\|", msg.get("content") or ""))  # (links in a spoiler)
    for a in msg.get("attachments") or []:
        if not isinstance(a, dict):
            continue
        kind, name = str(a.get("content_type") or ""), str(a.get("filename") or "file")
        secret = name.startswith("SPOILER_") or bool(int(a.get("flags") or 0) & (SPOILED | EXPLICIT))
        start = len(out)
        if kind.startswith("image") or IMAGE_NAME.search(name):
            gif = kind == "image/gif" or name.lower().endswith(".gif")
            if gif and int(a.get("size") or 0) <= MAX_GIF_BYTES:
                out.append({"k": "gif", "u": a.get("url") or a.get("proxy_url"), **sized(a)})
            else:
                out.append({"k": "img", "u": a.get("proxy_url") or a.get("url"), **sized(a)})
        elif kind.startswith("video") or VIDEO_NAME.search(name):
            still = a.get("proxy_url") or ""
            out.append({"k": "video", "u": still + ("&" if "?" in still else "?") + "format=jpeg" if still else "",
                        "n": name[:60], "v": 1, **sized(a)})
        else:
            out.append({"k": "file", "n": name[:60]})
        if secret:
            for m in out[start:]:
                m["s"] = 1
    for e in msg.get("embeds") or []:
        if not isinstance(e, dict):
            continue
        thumb, image = e.get("thumbnail") or {}, e.get("image") or {}
        secret = bool(e.get("url") and e["url"] in hidden) or any(
            int((e.get(k) or {}).get("flags") or 0) & EXPLICIT for k in ("thumbnail", "image", "video"))
        start = len(out)
        if e.get("type") == "gifv":
            gif = gif_of(e)
            if gif:
                out.append({"k": "gif", "u": gif, **sized(e.get("video") or thumb)})
            elif thumb:
                out.append({"k": "img", "u": thumb.get("proxy_url") or thumb.get("url"), **sized(thumb)})
        elif e.get("type") == "image" and thumb:
            url = thumb.get("proxy_url") or thumb.get("url") or ""
            out.append({"k": "gif" if ".gif" in url.split("?")[0].lower() else "img", "u": url, **sized(thumb)})
        elif image or (e.get("type") == "video" and thumb):
            pic = image or thumb
            out.append({"k": "img", "u": pic.get("proxy_url") or pic.get("url"), **sized(pic),
                        **({"v": 1} if e.get("type") == "video" else {})})
        if secret:
            for m in out[start:]:
                m["s"] = 1
    return [m for m in out if m["k"] in ("file", "video") or m.get("u")][:MAX_MEDIA]


class Watcher:
    """Follows Discord once signed in: your voice channel and who's talking in
    it, the alerts it pops up, and the messages in the server you're in."""

    def __init__(self, rpc, display, auth, cfg):
        self.rpc, self.display, self.cfg = rpc, display, cfg
        user = auth.get("user") or {}
        self.me = {"id": user.get("id") or "", "name": person(user)}
        self.scopes = set(auth.get("scopes") or [])
        self.voice = None      # {"id", "name", "guild_id", "guild", "since", "members": {id: member}}
        self.speaking = set()
        self.server = None     # {"id", "name"}: whose messages
        self.names = {}        # channel id -> name, of the server's text channels we follow
        self.messages = []     # oldest first
        self.alerts = deque(maxlen=MAX_ALERTS)
        self.guilds = {}       # id -> name
        self.want_seen = -1
        self.notes = {}        # what the screen's status line should say: {why: text}

    # -- starting
    def run(self):
        rpc = self.rpc
        rpc.subscribe("VOICE_CHANNEL_SELECT")
        if "rpc.notifications.read" in self.scopes:
            rpc.subscribe("NOTIFICATION_CREATE")
        else:
            self.notes["alerts"] = "Discord won't share alerts with this app"
        self.load_guilds()
        self.want_seen = self.display.want_version
        self.set_voice(rpc.call("GET_SELECTED_VOICE_CHANNEL"))
        while True:
            if self.display.want_version != self.want_seen:
                self.want_seen = self.display.want_version
                self.pick_server(again=True)
            event = rpc.next_event(0.5)
            if event:
                self.handle(event)
            self.display.put(self.state())

    def load_guilds(self):
        try:
            self.guilds = {g["id"]: g.get("name") or "" for g in (self.rpc.call("GET_GUILDS") or {}).get("guilds") or []}
        except RPCError as e:
            log.info("discord: couldn't list your servers: %s", e)

    def guild_name(self, gid):
        if gid and gid not in self.guilds:
            try:
                self.guilds[gid] = (self.rpc.call("GET_GUILD", {"guild_id": gid}) or {}).get("name") or ""
            except RPCError:
                self.guilds[gid] = ""
        return self.guilds.get(gid, "")

    # -- your voice channel
    def member(self, data):
        user = data.get("user") or {}
        vs = data.get("voice_state") or {}
        deaf = bool(vs.get("deaf") or vs.get("self_deaf"))
        return {"id": user.get("id") or "", "name": person(user, data.get("nick")),
                "mute": deaf or bool(vs.get("mute") or vs.get("self_mute") or vs.get("suppress")),  # (deafened, you can't talk)
                "deaf": deaf, "me": user.get("id") == self.me["id"]}

    def set_voice(self, channel):
        old = self.voice
        if old and (not channel or channel.get("id") != old["id"]):
            for evt in VOICE_EVENTS:
                self.rpc.unsubscribe(evt, {"channel_id": old["id"]})
        if not channel or not channel.get("id"):
            if old:
                log.info("discord: left %s", old["name"])
            self.voice = None
            self.speaking.clear()
            self.pick_server()
            return
        same = old and old["id"] == channel["id"]
        self.voice = {"id": channel["id"], "name": channel.get("name") or "voice",
                      "guild_id": channel.get("guild_id") or "", "guild": self.guild_name(channel.get("guild_id")),
                      "since": old["since"] if same else time.time(),
                      "members": {m["id"]: m for m in map(self.member, channel.get("voice_states") or [])}}
        if not same:
            self.speaking.clear()
            log.info("discord: in %s (%s), with %d", self.voice["name"], self.voice["guild"] or "a call",
                     len(self.voice["members"]))
            for evt in VOICE_EVENTS:
                try:
                    self.rpc.subscribe(evt, {"channel_id": channel["id"]})
                except RPCError as e:
                    log.info("discord: can't follow %s: %s", evt, e)
        self.pick_server()

    # -- the server whose messages show
    def pick_server(self, again=False):
        """The voice channel's server; or else the one the screen's settings
        name; or else the last one."""
        want = self.display.want
        gid = self.voice and self.voice["guild_id"]
        if not gid and want.get("server"):
            name = want["server"].strip().casefold()
            gid = next((i for i, n in self.guilds.items() if i == name or n.casefold() == name), None)
            if gid is None:
                self.load_guilds()
                gid = next((i for i, n in self.guilds.items() if i == name or n.casefold() == name), None)
            if gid is None:
                self.notes["server"] = f"no server called {want['server'][:24]}"
            else:
                self.notes.pop("server", None)
        else:
            self.notes.pop("server", None)
        if not gid:
            gid = self.server["id"] if self.server else self.cfg.get("last_server")
        if not gid:
            self.notes["server"] = "join a voice channel, or name a server"
        if gid and (again or not self.server or self.server["id"] != gid):
            self.follow_server(gid)

    def follow_server(self, gid):
        rpc = self.rpc
        for cid in self.names:
            for evt in MESSAGE_EVENTS:
                rpc.unsubscribe(evt, {"channel_id": cid})
        self.server = {"id": gid, "name": self.guild_name(gid)}
        self.names, self.messages = {}, []
        try:
            channels = (rpc.call("GET_CHANNELS", {"guild_id": gid}) or {}).get("channels") or []
        except RPCError as e:
            log.info("discord: couldn't list %s's channels: %s", self.server["name"], e)
            return
        wanted = self.display.want.get("channels") or []
        text = [c for c in channels if c.get("type") in TEXT_CHANNELS
                and (not wanted or (c.get("name") or "").casefold() in wanted)][:MAX_CHANNELS]
        self.names = {c["id"]: c.get("name") or "" for c in text}
        backlog, refused = [], 0
        for c in text:
            try:
                full = rpc.call("GET_CHANNEL", {"channel_id": c["id"]}) or {}
                backlog += [(c["id"], m) for m in (full.get("messages") or [])[-MAX_MESSAGES:] if isinstance(m, dict)]
                for evt in MESSAGE_EVENTS:
                    rpc.subscribe(evt, {"channel_id": c["id"]})
            except RPCError as e:
                refused += 1
                log.debug("discord: #%s: %s", c.get("name"), e)
        backlog.sort(key=lambda cm: when(cm[1].get("timestamp")))
        self.messages = [m for m in (self.message(msg, cid) for cid, msg in backlog) if m][-MAX_MESSAGES:]
        if text and refused == len(text):
            self.notes["messages"] = "Discord won't share messages with this app"
        else:
            self.notes.pop("messages", None)
        self.cfg["last_server"] = gid
        update_config(last_server=gid)
        log.info("discord: showing %s: %d text channels, %d messages", self.server["name"], len(text),
                 len(self.messages))

    def message(self, msg, channel_id=None):
        if msg.get("type", 0) not in CHAT_MESSAGES or not msg.get("id"):
            return None
        cid = channel_id or msg.get("channel_id")
        color = msg.get("author_color")
        if isinstance(color, int):
            color = f"#{color:06x}"
        mentioned = bool(msg.get("mention_everyone")) or any(
            isinstance(u, dict) and u.get("id") == self.me["id"] for u in msg.get("mentions") or [])
        out = {"id": msg["id"], "channel": self.names.get(cid, ""), "cid": cid,
               "author": person(msg.get("author"), msg.get("nick")),
               "color": color if isinstance(color, str) and COLOR.fullmatch(color) else None,
               "text": plain(msg, self.names), "t": when(msg.get("timestamp")), "mention": mentioned}
        try:  # (Discord's way: styled text, GIFs and pictures)
            out.update(rich=rich(msg, self.names), media=media_of(msg))
        except Exception:  # (a message it can't make out still shows as plain text)
            log.exception("discord: couldn't style message %s", msg.get("id"))
        if msg.get("edited_timestamp"):
            out["edited"] = 1
        return out

    # -- what Discord tells us
    def handle(self, event):
        evt, data = event.get("evt"), event.get("data") or {}
        if evt == "VOICE_CHANNEL_SELECT":
            cid = data.get("channel_id")
            channel = None
            if cid:
                try:
                    channel = self.rpc.call("GET_CHANNEL", {"channel_id": cid})
                except RPCError as e:
                    log.info("discord: couldn't read your voice channel: %s", e)
                    channel = {"id": cid, "name": "voice", "guild_id": data.get("guild_id")}
            self.set_voice(channel)
        elif evt in ("VOICE_STATE_CREATE", "VOICE_STATE_UPDATE") and self.voice:
            m = self.member(data)
            if m["id"]:
                self.voice["members"][m["id"]] = m
        elif evt == "VOICE_STATE_DELETE" and self.voice:
            uid = (data.get("user") or {}).get("id")
            self.voice["members"].pop(uid, None)
            self.speaking.discard(uid)
        elif evt == "SPEAKING_START":
            self.speaking.add(data.get("user_id"))
        elif evt == "SPEAKING_STOP":
            self.speaking.discard(data.get("user_id"))
        elif evt == "MESSAGE_CREATE" and data.get("channel_id") in self.names:
            m = self.message(data.get("message") or {}, data.get("channel_id"))
            if m:
                self.messages = (self.messages + [m])[-MAX_MESSAGES:]
        elif evt == "MESSAGE_UPDATE" and "content" in (data.get("message") or {}):
            m = self.message(data.get("message") or {}, data.get("channel_id"))
            if m:
                self.messages = [m if old["id"] == m["id"] else old for old in self.messages]
        elif evt == "MESSAGE_DELETE":
            gone = (data.get("message") or {}).get("id")
            self.messages = [m for m in self.messages if m["id"] != gone]
        elif evt == "NOTIFICATION_CREATE":
            msg = data.get("message") or {}
            self.alerts.append({"id": str(msg.get("id") or uuid.uuid4().hex[:12]),
                                "title": " ".join(str(data.get("title") or "Discord").split())[:80],
                                "body": " ".join(str(data.get("body") or "").split())[:200], "t": time.time()})
            log.info("discord: alert: %s", data.get("title"))

    def state(self):
        voice = None
        if self.voice:
            members = sorted(self.voice["members"].values(), key=lambda m: (m["name"].casefold(), m["id"]))
            voice = {"channel": self.voice["name"], "guild": self.voice["guild"], "since": self.voice["since"],
                     "members": [dict(m, speaking=m["id"] in self.speaking) for m in members[:MAX_MEMBERS]]}
        note = next(iter(self.notes.values()), "")
        return {"helper": HELPER, "phase": "ok", "note": note, "user": self.me, "server": self.server,
                "voice": voice, "messages": [{k: v for k, v in m.items() if k != "cid"} for m in self.messages],
                "alerts": list(self.alerts)}


# ---------------------------------------------------------------- the display

class Display:
    """Posts the latest state to the display's Discord screen, from a thread
    of its own: right away when it changes (PUSH_GAP apart at most), and every
    HEARTBEAT s regardless; nothing while the state's None. Its answers say
    what the screen's settings want. `address` gives the display's (host,
    port), asked each time, so the tray can move it."""

    def __init__(self, address, dump=False):
        self.address, self.dump = address, dump
        self.host, self.port = address()
        self.ip = None  # resolved once (mDNS is slow), again after a failure or a move
        self.lock = threading.Lock()
        self.latest = None
        self.changed = threading.Event()
        self.stopping = threading.Event()
        self.want = {"server": "", "channels": []}
        self.want_version = 0
        self.trouble = None  # what went wrong last, so it's logged once, not every 10 s
        # LAN requests only: skip any system proxy.
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def put(self, state):
        with self.lock:
            if state != self.latest:
                self.latest = state
                self.changed.set()

    def start(self):
        threading.Thread(target=self.run, daemon=True, name="discord-display").start()

    def stop(self):
        self.stopping.set()
        self.changed.set()

    def run(self):
        sent_at = 0.0
        while not self.stopping.is_set():
            self.changed.wait(HEARTBEAT)
            time.sleep(max(0.0, PUSH_GAP - (time.monotonic() - sent_at)))
            self.changed.clear()
            with self.lock:
                state = self.latest
            if state is None or self.stopping.is_set():
                continue
            sent_at = time.monotonic()
            if self.dump:
                print(json.dumps(state, ensure_ascii=False, indent=1), flush=True)
                continue
            wait = self.post(state)
            if wait:
                time.sleep(wait)  # (what changes meanwhile goes with the next try)

    def body(self, state):
        data = json.dumps(state, ensure_ascii=False).encode("utf-8")
        while len(data) > MAX_BODY and state.get("messages"):
            state = dict(state, messages=state["messages"][len(state["messages"]) // 4 + 1:])
            data = json.dumps(state, ensure_ascii=False).encode("utf-8")
        return data

    def post(self, state):
        """Send it; how long to wait before trying again if it didn't go."""
        try:
            if (self.host, self.port) != self.address():
                self.host, self.port = self.address()
                self.ip, self.trouble = None, None
            if self.ip is None:
                self.ip = socket.getaddrinfo(self.host, self.port, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
            req = urllib.request.Request(f"http://{self.ip}:{self.port}/discord/state", data=self.body(state),
                                         headers={"Content-Type": "application/json"}, method="POST")
            with self.opener.open(req, timeout=5) as r:
                reply = json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            self.problem("the display has no Discord screen: install it from the Screen Market"
                         if e.code == 404 else f"the display said {e.code}")
            return 30 if e.code == 404 else 10
        except (OSError, ValueError) as e:
            self.ip = None
            self.problem(f"can't reach the display at {self.host}:{self.port} ({e})")
            return 5
        if self.trouble:
            log.info("display: reached it again")
        elif self.trouble is None:
            log.info("display: the Discord screen at %s:%s is listening", self.host, self.port)
        self.trouble = ""
        want = reply.get("want") if isinstance(reply.get("want"), dict) else {}
        want = {"server": str(want.get("server") or ""),
                "channels": [str(c).casefold() for c in want.get("channels") or [] if c]}
        if want != self.want:
            self.want = want
            self.want_version += 1
        return 0

    def problem(self, text):
        if text != self.trouble:
            log.warning("display: %s", text)
        self.trouble = text


def waiting_state(phase, note):
    return {"helper": HELPER, "phase": phase, "note": note}


# ---------------------------------------------------------------- running it

class DiscordHelper:
    """Discord's side of the display's Discord screen, in two threads of its
    own: one talks to Discord, the other to the display. The Windows tray
    runs one, switched on while the display has a Discord screen; main()
    runs one for the command line.

    It says nothing to the display until this computer has a Discord app set
    up and isn't signed out, so a helper on another computer can feed the
    screen instead. When Discord needs you (a wrong Client ID, Authorize
    turned down...) it waits, saying why, until set_app() or sign_in()."""

    def __init__(self, address, hints="cli", dump=False):
        self.display = Display(address, dump)
        self.hints = HINTS[hints]
        self.enabled = threading.Event()   # the display has a Discord screen
        self.stopping = threading.Event()
        self.wake = threading.Event()      # look again now: set up, signed in or out, switched on or off
        self.halt = threading.Event()      # drop the connection to Discord we have
        self.phase, self.note = "off", ""  # what the screen's told (QUIET: nothing)
        self.waiting = None                # the NeedsYou kind it's waiting on you for
        cfg = load_config()
        self.set_up, self.signed_out = has_app(cfg), bool(cfg.get("signed_out"))
        self.watcher = None                # while signed in

    # -- for the tray
    def start(self):
        self.display.start()
        threading.Thread(target=self.run, daemon=True, name="discord").start()

    def stop(self):
        self.stopping.set()
        self.kick()
        self.display.stop()

    def set_enabled(self, on):
        if on != self.enabled.is_set():
            (self.enabled.set if on else self.enabled.clear)()
            self.kick()

    def set_app(self, client_id, secret=None):
        """A new Client ID (and Secret; None keeps the saved one): sign in with it."""
        cfg = load_config()
        update_config(client_id=client_id, client_secret=secret or cfg.get("client_secret"), signed_out=None,
                      token=None if client_id != cfg.get("client_id") else cfg.get("token"))
        self.set_up, self.signed_out = True, False
        self.kick()

    def sign_in(self):
        update_config(signed_out=None)
        self.signed_out = False
        self.kick()

    def sign_out(self):
        """Forget Discord's tokens, and say nothing to the display until sign_in()."""
        update_config(token=None, signed_out=True)
        self.signed_out = True
        self.kick()

    def kick(self):
        self.halt.set()
        self.wake.set()

    def summary(self):
        """How it's going, a line or two for the tray's menu."""
        w = self.watcher
        if self.phase == "ok" and w:
            lines = [f"Signed in as {w.me['name']}"]
            if w.voice:
                lines.append(f"In {w.voice['name']}" + (f" ({w.voice['guild']})" if w.voice["guild"] else ""))
            elif w.server:
                lines.append(f"Showing {w.server['name'] or 'a server'}")
            note = next(iter(w.notes.values()), "")
            return lines + ([note[:1].upper() + note[1:]] if note else [])
        note = {"off": "Off", "setup": "Not set up on this PC", "signed_out": "Signed out"}.get(self.phase, self.note)
        return [note[:1].upper() + note[1:]]

    # -- its threads
    def say(self, phase, note, waiting=None):
        self.phase, self.note, self.waiting = phase, note, waiting
        self.display.put(None if phase in QUIET else waiting_state(phase, note))

    def pause(self, secs=None):
        """Wait secs (None: until something changes), or until something changes."""
        end = None if secs is None else time.monotonic() + secs
        while not self.wake.is_set() and not self.stopping.is_set():
            left = 1.0 if end is None else min(1.0, end - time.monotonic())
            if left <= 0:
                return
            self.wake.wait(left)

    def run(self):
        gone_logged = False
        while not self.stopping.is_set():
            self.wake.clear()
            self.halt.clear()
            cfg = load_config()
            self.set_up, self.signed_out = has_app(cfg), bool(cfg.get("signed_out"))
            if not self.enabled.is_set() or not self.set_up or self.signed_out:
                self.say("off" if not self.enabled.is_set() else "setup" if not self.set_up else "signed_out", "")
                self.pause()
                continue
            rpc = RPC(cfg["client_id"], self.halt)
            wait = 0  # s before trying again; None: until something changes
            try:
                self.say("connecting", "talking to Discord...")
                rpc.connect()
                gone_logged = False
                auth = sign_in(rpc, cfg, self.say)
                log.info("discord: signed in as %s", person(auth.get("user")))
                self.watcher = Watcher(rpc, self.display, auth, cfg)
                self.phase, self.note, self.waiting = "ok", "", None
                self.watcher.run()
            except Closed as e:
                if not self.halt.is_set():  # (if we dropped it, look again straight away)
                    if not gone_logged:
                        log.info("discord: %s - looking for it every %d s", e, RETRY_SECS)
                        gone_logged = True
                    self.say("closed", "Discord isn't running")
                    wait = RETRY_SECS
            except NeedsYou as e:
                wait = self.stuck(e.kind, e)
            except RPCError as e:
                if e.code in (4000, 4007):  # (Discord doesn't know the Client ID)
                    wait = self.stuck("id", e)
                else:
                    log.warning("discord: Discord said: %s (%s)", e, e.code)
                    self.say("error", f"Discord said: {e}"[:48])
                    wait = 15
            except OAuthError as e:
                log.warning("discord: signing in failed: %s", e)
                self.say("error", f"sign-in failed: {e}"[:48])
                wait = 60
            finally:
                rpc.close()
                self.watcher = None
            if wait != 0:
                self.pause(wait)
        self.display.put(None)

    def stuck(self, kind, why):
        """Discord needs you: say what to do, and wait until something changes."""
        log.warning("discord: %s - waiting for you", why)
        self.say("error", self.hints[kind], waiting=kind)
        return None


def ask_app(cfg):
    """The Discord app's Client ID and Secret, typed in: (id, secret)."""
    if not sys.stdin.isatty():
        sys.exit(f"No Discord app set up yet: run this once in a terminal, or put client_id and "
                 f"client_secret in {CONFIG}")
    print(SETUP + "\n")
    cid = ""
    while not cid.isdigit():
        cid = input("Client ID: ").strip()
    secret = ""
    while not secret:
        secret = getpass.getpass("Client Secret (it isn't shown as you type): ").strip()
    return cid, secret


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--host", help="the display's address (default: as last time, else claude-display.local)")
    ap.add_argument("--port", type=int, help="its port (default: as last time, else 8080)")
    ap.add_argument("--setup", action="store_true", help="type in the Discord app's Client ID and Secret again")
    ap.add_argument("--dump", action="store_true", help="print what it would send the display, and send nothing")
    ap.add_argument("--forget", action="store_true", help="forget Discord's sign-in, and stop")
    ap.add_argument("-v", "--verbose", action="store_true")
    args = ap.parse_args()
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO, format="%(asctime)s %(message)s",
                        datefmt="%H:%M:%S")

    cfg = load_config()
    if args.forget:
        update_config(token=None)
        print("Forgot Discord's sign-in: next time, Discord asks you to Authorize again.")
        return
    app = {}
    if args.setup or not has_app(cfg):
        cid, secret = ask_app(cfg)
        app = dict(client_id=cid, client_secret=secret, token=None if cid != cfg.get("client_id") else cfg.get("token"))
    # (running this is signing in: even if the tray's Sign out was the last word)
    cfg = update_config(host=args.host or cfg.get("host") or "claude-display.local",
                        port=args.port or cfg.get("port") or 8080, signed_out=None, **app)

    helper = DiscordHelper(lambda: (cfg["host"], cfg["port"]), hints="cli", dump=args.dump)
    helper.enabled.set()
    helper.display.start()
    log.info("discord: helper for the display at %s:%s", cfg["host"], cfg["port"])
    helper.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
