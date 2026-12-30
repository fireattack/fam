# fam

Record FAM live broadcasts to MKV without re-encoding. Requires Google Chrome and [uv](https://docs.astral.sh/uv/).

```sh
git clone https://github.com/fireattack/fam.git
cd fam
uv run fam "https://fanclub.example/broadcast/ID" -u "you@example.com"
```

Use your broadcast URL and email. Enter your password when prompted. Press Ctrl+C to stop.

Run `uv run fam --help` for options.
