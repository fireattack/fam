"""Record H.264/Opus FAM broadcasts without re-encoding."""

import argparse
import base64
import getpass
import io
import json
import logging
import os
import re
import signal
import struct
import sys
import time
from collections import deque
from datetime import datetime
from fractions import Fraction
from importlib.metadata import distribution
from pathlib import Path
from urllib.parse import urlsplit

from playwright.sync_api import Error as BrowserError
from playwright.sync_api import sync_playwright


def _load_pyav():
    # A standalone av.py on PYTHONPATH can shadow the installed PyAV package.
    sys.path.insert(0, str(distribution("av").locate_file("")))
    try:
        import av

        return av
    finally:
        sys.path.pop(0)


av = _load_pyav()
LOG = logging.getLogger("fam")
HOOK = r"""
(() => {
 if (window.top !== window || location.origin + location.pathname !== TARGET) return;
 if (!window.RTCRtpScriptTransform) {
   window.famReceive("Chrome lacks RTCRtpScriptTransform"); return;
 }
 function workerMain() {
   const queue = [];
   function flush() { if (queue.length) postMessage(queue.splice(0)); }
   setInterval(flush, 200);
   self.onmessage = () => flush();
   self.onrtctransform = ({transformer:t}) => {
     const {kind,id} = t.options;
     t.readable.pipeThrough(new TransformStream({
       transform(frame,controller) {
         const m = frame.getMetadata(), a = new Uint8Array(frame.data);
         let data = '';
         for (let i=0; i<a.length; i+=16384)
           data += String.fromCharCode(...a.subarray(i,i+16384));
         queue.push([id,kind,m.payloadType,Date.now(),frame.timestamp,
                     frame.type === 'key',m.synchronizationSource,btoa(data)]);
         controller.enqueue(frame);
       }
     })).pipeTo(t.writable).finally(flush);
   };
 }
 const url = URL.createObjectURL(new Blob(['('+workerMain.toString()+')()'],
                                          {type:'text/javascript'}));
 const worker = new Worker(url);
 URL.revokeObjectURL(url);
 const tracks = new Map();
 let next = 0;
 worker.onerror = () => window.famReceive("WebRTC worker failed");
 worker.onmessage = ({data}) => {
   const codecs = new Map();
   for (const row of data) {
     const [id,kind,pt] = row;
     const key = id+':'+pt;
     if (!codecs.has(key)) {
       const {r,pc} = tracks.get(id);
       const c = r.getParameters().codecs?.find(c=>c.payloadType===pt);
       const sdp = pc.remoteDescription?.sdp || '';
       const section = sdp.split('m='+kind+' ')[1]?.split('\nm=')[0];
       const fallback = section?.match(new RegExp('a=rtpmap:'+pt+' ([^/]+)'));
       codecs.set(key,(c?.mimeType.split('/')[1] || fallback?.[1] || 'unknown').toLowerCase());
     }
     row[2] = codecs.get(key);
   }
   window.famReceive(data);
 };
 window.famFlush = () => worker.postMessage('flush');
 const seen = new WeakSet();
 window.RTCPeerConnection = new Proxy(window.RTCPeerConnection,{
   construct(C,args) {
     const pc = new C(...args);
     pc.addEventListener('track',({receiver:r,track})=>{
       if (seen.has(r)) return;
       seen.add(r);
       if (r.transform) {window.famReceive("Receiver already has a transform");return;}
       const id = ++next;
       tracks.set(id,{r,pc});
       r.transform = new RTCRtpScriptTransform(worker,{id,kind:track.kind});
     });
     return pc;
   }
 });
})();
"""

# arrival ms, RTP timestamp, SSRC, packet kind (audio/delta/key), bytes
HEADER = struct.Struct(">QIIBI")
MAGIC = b"FAM1"


def packets(src):
    if src.read(4) != MAGIC:
        raise ValueError("Invalid FAM packet file")
    while header := src.read(HEADER.size):
        if len(header) != HEADER.size:
            break
        tm, rtp, ssrc, kind, size = HEADER.unpack(header)
        if kind > 2 or size > 32_000_000:
            raise ValueError("Invalid packet")
        body = src.read(size)
        if len(body) != size:
            break
        yield tm, rtp, ssrc, kind, body


class Clock:
    """Map a track's wrapping RTP clock to the common recording start."""

    def __init__(self, rate):
        self.rate = rate
        self.prev = None
        self.last = -1

    def stamp(self, elapsed, rtp, ssrc):
        wall = round(elapsed * self.rate / 1000)
        t = wall
        if self.prev and self.prev[0] == ssrc:
            _, old, pts = self.prev
            delta = (rtp - old + 2**31) % 2**32 - 2**31
            t = pts + delta
            if abs(t - wall) > 2 * self.rate:
                t = wall
        self.prev = ssrc, rtp, t
        if t <= self.last:
            return None
        self.last = t
        return t


class Writer:
    def __init__(self, path, raw=False):
        self.path = path
        self.file = None
        self.out = None
        self.raw = None
        self.count = [0, 0]
        self.clocks = [Clock(48000), Clock(90000)]
        self.pending = deque(maxlen=250)
        if raw:
            self.raw = path.with_suffix(".famraw").open("xb")
            self.raw.write(MAGIC)

    def start(self, tm, body):
        with av.open(io.BytesIO(body), format="h264") as src:
            stream = src.streams.video[0]
            LOG.info(
                "H.264 %sx%s → %s",
                stream.codec_context.width,
                stream.codec_context.height,
                self.path,
            )
            self.file = self.path.open("xb")
            self.out = av.open(
                self.file,
                "w",
                format="matroska",
                options={"flush_packets": "1", "cluster_time_limit": "2000"},
            )
            video = self.out.add_stream_from_template(stream)
        audio = self.out.add_stream("libopus", rate=48000)
        audio.codec_context.layout = "stereo"
        self.streams = audio, video
        self.out.start_encoding()
        self.start_ms = tm
        for row in self.pending:
            self.mux(*row)
        self.pending.clear()

    def write(self, tm, rtp, ssrc, kind, body):
        if self.raw:
            self.raw.write(HEADER.pack(tm, rtp, ssrc, kind, len(body)) + body)
        if self.out is None:
            if kind == 0:
                self.pending.append((tm, rtp, ssrc, kind, body))
            if kind != 2:
                return
            self.start(tm, body)
        self.mux(tm, rtp, ssrc, kind, body)

    def mux(self, tm, rtp, ssrc, kind, body):
        idx = int(kind != 0)
        clock = self.clocks[idx]
        t = clock.stamp(tm - self.start_ms, rtp, ssrc)
        if t is None:
            return
        pkt = av.Packet(body)
        pkt.stream = self.streams[idx]
        pkt.time_base = Fraction(1, clock.rate)
        pkt.pts = pkt.dts = t
        pkt.is_keyframe = kind != 1
        if not idx:
            pkt.duration = 960
        self.out.mux(pkt)
        self.count[idx] += 1

    def close(self):
        try:
            if self.out is not None:
                self.out.close()
        finally:
            if self.file:
                self.file.close()
            if self.raw:
                self.raw.close()
        LOG.info("Saved %s video and %s audio packets", self.count[1], self.count[0])
        if self.count[1] and not self.count[0]:
            LOG.warning("No audio received")


def target(url):
    parsed = urlsplit(url)
    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username is not None
        or parsed.port not in (443, None)
        or not re.fullmatch(r"[a-z0-9.-]+", parsed.hostname)
        or not re.fullmatch(r"/broadcast/[\w-]+/?", parsed.path)
    ):
        raise ValueError("Expected https://HOST/broadcast/ID")
    return "https://" + parsed.hostname, parsed.path


def output(dest, title):
    path = Path(dest).expanduser()
    if path.suffix.lower() != ".mkv" or path.is_dir():
        title = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", title).strip(" .")[:100]
        path /= (
            datetime.now().strftime("%Y%m%d-%H%M%S-") + (title or "broadcast") + ".mkv"
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"Output exists: {path}")
    return path


class Receiver:
    def __init__(self):
        self.writer = None
        self.queue = deque(maxlen=300)
        self.error = None
        self.last = None
        self.tracks = {}

    def receive(self, source, rows):
        if source["frame"] != source["page"].main_frame or self.error:
            return
        try:
            if isinstance(rows, str):
                self.error = ValueError(f"Browser capture failed: {rows}")
                return
            for ident, kind, codec, tm, rtp, key, ssrc, data in rows:
                if codec != {"audio": "opus", "video": "h264"}[kind]:
                    raise ValueError(f"Unsupported {kind} codec: {codec}")
                if kind not in self.tracks:
                    LOG.info("Receiving %s (%s)", kind, codec)
                    LOG.debug("Track %s, SSRC %s", ident, ssrc)
                    self.tracks[kind] = ident
                if self.tracks[kind] != ident:
                    continue
                row = (
                    tm,
                    rtp,
                    ssrc or 0,
                    0 if kind == "audio" else 2 if key else 1,
                    base64.b64decode(data, validate=True),
                )
                if self.writer:
                    self.writer.write(*row)
                else:
                    self.queue.append(row)
                if kind == "video":
                    self.last = time.monotonic()
        except (ValueError, TypeError, KeyError, OSError, struct.error) as e:
            self.error = e

    def attach(self, writer):
        self.writer = writer
        while self.queue:
            writer.write(*self.queue.popleft())


def login(page, origin, user, pw):
    page.goto(origin + "/login", wait_until="domcontentloaded")
    email = page.get_by_placeholder("メールアドレス", exact=True)
    email.wait_for(timeout=15000)
    if page.evaluate("location.origin") != origin:
        raise ValueError("Login redirected to a different site")
    email.fill(user)
    page.get_by_placeholder("パスワード", exact=True).fill(pw)
    page.get_by_text("上記の内容でログイン", exact=True).click()
    page.wait_for_url(
        lambda u: urlsplit(u).path.rstrip("/") != "/login",
        timeout=15000,
        wait_until="domcontentloaded",
    )


class MissingVideo(ValueError):
    pass


def record(page, args, origin, path, stop):
    rx = Receiver()
    page.expose_binding("famReceive", rx.receive)
    page.add_init_script(script=HOOK.replace("TARGET", json.dumps(origin + path)))
    writer = None
    started = report = time.monotonic()
    try:
        page.goto(args.url, wait_until="domcontentloaded")
        if page.evaluate("location.origin + location.pathname") != origin + path:
            raise ValueError(
                "Unexpected broadcast redirect. Check login and membership."
            )
        LOG.info("Waiting for WebRTC video…")
        while not stop():
            page.wait_for_timeout(250)
            now = time.monotonic()
            if rx.error:
                raise rx.error
            if rx.last and not writer:
                title = page.evaluate(
                    "document.querySelector('h1')?.innerText || document.title"
                )
                writer = Writer(output(args.output, title), args.keep_raw)
                rx.attach(writer)
            if writer and writer.count[1]:
                if now - report >= 5:
                    size = writer.file.tell()
                    duration = writer.clocks[1].last / 90000
                    LOG.info(
                        "%s | %.1f MiB | %.2f Mbps",
                        time.strftime("%H:%M:%S", time.gmtime(duration)),
                        size / 2**20,
                        size * 8 / max(1, duration) / 1e6,
                    )
                    report = now
                if now - rx.last > args.timeout:
                    LOG.info("Video inactive for %ss", args.timeout)
                    break
            elif (not args.wait or rx.last) and now - started > args.timeout:
                raise MissingVideo(
                    "No H.264 keyframe. Check broadcast status and access."
                )
            elif args.wait and now - report > 30:
                report = now
                if not rx.last:
                    LOG.info("Checking for broadcast start…")
                    rx.tracks.clear()
                    rx.queue.clear()
                    page.reload(wait_until="domcontentloaded")
                    started = time.monotonic()
        if not page.is_closed():
            page.evaluate("window.famFlush?.()")
            page.wait_for_timeout(350)
        if rx.error:
            raise rx.error
    finally:
        if writer:
            writer.close()
    return bool(writer and writer.count[1])


def parser():
    p = argparse.ArgumentParser(prog="fam", description=__doc__)
    p.add_argument("url", help="https://HOST/broadcast/ID or local .famraw file")
    p.add_argument("-u", "--username", help="Fan club email (default FAM_USERNAME)")
    p.add_argument(
        "-p",
        "--password",
        help="Prefer FAM_PASSWORD or hidden prompt to avoid shell history",
    )
    p.add_argument("-o", "--output", default=".", help="Directory or new .mkv file")
    p.add_argument(
        "-w",
        "--wait",
        action="store_true",
        help="Wait for broadcast start, polling every 30 seconds",
    )
    p.add_argument(
        "-r",
        "--retry",
        type=int,
        default=0,
        help="Extra connection attempts, one file per attempt",
    )
    p.add_argument(
        "--timeout", type=int, default=90, help="Seconds without video before stopping"
    )
    p.add_argument(
        "--keep-raw", action="store_true", help="Also save binary packets (.famraw)"
    )
    p.add_argument("--headed", action="store_true", help="Show Chrome")
    p.add_argument("--verbose", action="store_true")
    return p


def run(args):
    if args.url.endswith(".famraw") and "://" not in args.url:
        writer = Writer(output(args.output, Path(args.url).stem))
        try:
            with open(args.url, "rb") as f:
                for row in packets(f):
                    writer.write(*row)
        finally:
            writer.close()
        return 0 if writer.count[1] else 1
    origin, path = target(args.url)
    if args.timeout < 1 or args.retry < 0:
        raise ValueError("Invalid timeout or retry count")
    LOG.info("Login destination: %s", origin)
    user = args.username or os.getenv("FAM_USERNAME") or input("Email: ").strip()
    password = args.password or os.getenv("FAM_PASSWORD") or getpass.getpass()
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chrome",
            headless=not args.headed,
            args=["--autoplay-policy=no-user-gesture-required"],
            handle_sigint=False,
        )
        context = browser.new_context()
        page = context.new_page()
        try:
            login(page, origin, user, password)
        except BrowserError:
            raise ValueError(
                "Login failed. Check account, site, and Chrome with --headed."
            ) from None
        page.close()
        original = signal.signal(signal.SIGINT, stop)
        dest = Path(args.output)
        saved = False
        try:
            for attempt in range(args.retry + 1):
                if stopped:
                    break
                if attempt:
                    LOG.info("Reconnect %s/%s", attempt, args.retry)
                    time.sleep(2)
                    if dest.suffix.lower() == ".mkv":
                        args.output = dest.with_name(
                            f"{dest.stem}-part{attempt + 1}.mkv"
                        )
                page = context.new_page()
                try:
                    saved = record(page, args, origin, path, lambda: stopped) or saved
                except BrowserError:
                    if attempt == args.retry:
                        raise
                    LOG.warning("Browser session interrupted")
                except MissingVideo as error:
                    if attempt == args.retry:
                        raise
                    LOG.warning("%s", error)
                finally:
                    if not page.is_closed():
                        page.close()
        finally:
            signal.signal(signal.SIGINT, original)
            browser.close()
    return 0 if saved or stopped else 1


def main():
    args = parser().parse_args()
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S"
    )
    if args.verbose:
        LOG.setLevel(logging.DEBUG)
    try:
        return run(args)
    except KeyboardInterrupt:
        return 130
    except (BrowserError, ValueError, OSError, EOFError) as e:
        LOG.error("%s", e, exc_info=args.verbose)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
