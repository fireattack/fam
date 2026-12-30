import io
import time

import pytest
from playwright.sync_api import sync_playwright

import fam


def test_wrap():
    c = fam.Clock(90000)
    assert c.stamp(0, 2**32 - 1000, 1) == 0
    assert c.stamp(33, 2000, 1) == 3000
    assert c.stamp(33, 2000, 1) is None
    assert c.stamp(100, 10, 2) == 9000


def test_incomplete_tail():
    row = fam.HEADER.pack(20, 100, 12, 2, 3) + b"abc"
    assert list(fam.packets(io.BytesIO(fam.MAGIC + row + row[:-1]))) == [
        (20, 100, 12, 2, b"abc")
    ]


def test_destination(tmp_path):
    path = fam.output(tmp_path, "a:b/c")
    assert path.name.endswith("a_b_c.mkv")
    path.touch()
    with pytest.raises(FileExistsError):
        fam.output(path, "ignored")


@pytest.mark.parametrize(
    "url",
    ["http://host/broadcast/1", "https://user@host/broadcast/1", "https://host/login"],
)
def test_invalid(url):
    with pytest.raises(ValueError):
        fam.target(url)


# Both peers run in a single local Chrome page. No account or external server.
LOOPBACK = """<h1>Local test</h1><script>
async function test(){
 const a=new RTCPeerConnection(), b=new RTCPeerConnection();
 window.peers=[a,b];
 const canvas=document.createElement('canvas'),ctx=canvas.getContext('2d');
 canvas.width=320;canvas.height=180;
 setInterval(()=>{ctx.fillStyle='hsl('+Date.now()%360+',80%,50%)';ctx.fillRect(0,0,320,180)},40);
 const audio=new AudioContext(), sink=audio.createMediaStreamDestination();
 const tone=audio.createOscillator();tone.connect(sink);tone.start();
 window.audio=audio;
 const video=a.addTransceiver(canvas.captureStream(25).getVideoTracks()[0],{direction:'sendonly'});
 video.setCodecPreferences(RTCRtpSender.getCapabilities('video').codecs.filter(c=>c.mimeType==='video/H264'));
 a.addTrack(sink.stream.getAudioTracks()[0]);
 a.onicecandidate=e=>{if(e.candidate)b.addIceCandidate(e.candidate)};
 b.onicecandidate=e=>{if(e.candidate)a.addIceCandidate(e.candidate)};
 await a.setLocalDescription(await a.createOffer());
 await b.setRemoteDescription(a.localDescription);
 await b.setLocalDescription(await b.createAnswer());
 await a.setRemoteDescription(b.localDescription);
}
test();
</script>"""


def test_chrome(tmp_path):
    origin = "https://fam.test"
    args = fam.parser().parse_args(
        [
            origin + "/broadcast/test",
            "-o",
            str(tmp_path / "test.mkv"),
            "--keep-raw",
            "--timeout",
            "6",
        ]
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(
            channel="chrome", args=["--autoplay-policy=no-user-gesture-required"]
        )
        page = browser.new_page()
        page.route(
            "**/*", lambda route: route.fulfill(content_type="text/html", body=LOOPBACK)
        )
        deadline = time.monotonic() + 4
        assert fam.record(
            page, args, *fam.target(args.url), lambda: time.monotonic() > deadline
        )
        browser.close()
    recovered = tmp_path / "recovered.mkv"
    assert (
        fam.run(
            fam.parser().parse_args(
                [str(tmp_path / "test.famraw"), "-o", str(recovered)]
            )
        )
        == 0
    )
    for f in [tmp_path / "test.mkv", recovered]:
        for stream in ["video", "audio"]:
            with fam.av.open(str(f)) as src:
                assert sum(1 for _ in src.decode(**{stream: 0})) > 5


def test_login():
    origin = "https://fam.test"
    form = """<form action="/" method="get"><input placeholder="メールアドレス">
    <input type="password" placeholder="パスワード">
    <button>上記の内容でログイン</button></form>"""
    with sync_playwright() as pw:
        browser = pw.chromium.launch(channel="chrome")
        page = browser.new_page()
        page.route(
            "**/*",
            lambda route: route.fulfill(
                content_type="text/html; charset=utf-8", body=form
            ),
        )
        fam.login(page, origin, "viewer@example.test", "test only")
        assert page.url.startswith(origin + "/") and "login" not in page.url
        browser.close()
