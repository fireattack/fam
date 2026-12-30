# FAM recorder

Save a live FAM fan club broadcast to Matroska using your own membership.
The recorder starts a separate Chrome session, signs in on the URL's host
and copies incoming H.264 and Opus packets before decoding. It works in
the background and does not record the desktop, chat, or microphone.

## Quick start

Install Git, Google Chrome and uv. Replace the example URL and email before running the recorder.

```powershell
git clone https://github.com/fireattack/fam.git
Set-Location fam
uv sync --locked
uv run fam "https://fanclub.example/broadcast/ID" -u "you@example.com" -o "$HOME\Videos"
```

The password prompt hides input. For a single command, use

```powershell
uv run fam "https://fanclub.example/broadcast/ID" -u "you@example.com" -p 'your-password' -o "show.mkv"
```

Replace the example URL with your live broadcast URL. Only pass URLs you trust. Credentials go to
the login page on that host. Command-line passwords can appear in shell history
and process listings. For unattended runs, the program also reads
`FAM_USERNAME` and `FAM_PASSWORD` when the corresponding flags are absent.
The script does not write credentials or session cookies to the project.

With pip, install in a virtual environment using `python -m pip install .`
and run `fam --help`. You can also run `python fam.py` with the same arguments
when Playwright and PyAV are installed. The normal recording path uses
PyAV and requires no separate FFmpeg executable.

## Recording

Press **Ctrl+C once** to finish and close the MKV. No fixed duration limit
applies. The default output is a timestamped title in the working directory.
Existing files are never overwritten.

| Option | Behavior |
| --- | --- |
| `-u`, `--username` | Login email |
| `-p`, `--password` | Login password |
| `-o`, `--output` | Directory or new file ending in .mkv |
| `-w`, `--wait` | Check every 30 seconds until video starts. Stop manually if access is denied. |
| `--timeout N` | Allow N seconds for the first keyframe or for video to resume, default 90 |
| `-r N`, `--retry N` | Reopen the broadcast up to N times on timeout or page failure, default 0. Each attempt uses a separate file. |
| `--keep-raw` | Also save the compressed packets as a .famraw file, roughly doubling disk usage |
| `--headed` | Show the recording browser |
| `--verbose` | Display track IDs and diagnostics |

A normal broadcast ending also looks like an inactivity timeout. With retries
enabled, the recorder may check again after the show. Retries reuse the same
browser login. A new login may interrupt another viewer on the same account.

To rebuild an MKV after an interruption, run

```powershell
uv run fam "show.famraw" -o "recovered.mkv"
```

Recovery uses complete binary records through the last readable packet.
It cannot restore missing footage.

## Compatibility

The login flow targets the Japanese FAM email form and /broadcast/ID URLs.
Other domains with the same form may work. Chrome must support RTCRtpScriptTransform.
The recorder uses the negotiated codec mapping and takes the first video and
audio tracks. It expects H.264 and Opus and starts at a video keyframe.
Multiple presenters, alternative codecs, protected streams and on-demand
archives are outside the tested scope. Track timing uses RTP timestamps
with the initial offset estimated from arrival time. Network jitter can
affect lip sync. The recorder cannot rewind a live broadcast.

## Development

```powershell
uv run pytest -q
uv run ruff check .
uv run ruff format --check .
uv build
```

The tests use a mock login and synthetic WebRTC peers inside Chrome. They
need no fan club credentials. The project includes its dependencies in
pyproject.toml and pins the development environment in uv.lock.
