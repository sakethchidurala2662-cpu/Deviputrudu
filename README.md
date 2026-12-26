# Deviputrudu
0.6 by 1 and 2

## Automatic video editing

Put raw videos in `input/`, run one command, and collect the results from `output/`:

| File | What it is |
|---|---|
| `NAME_edited.mp4` | Silences cut out, sound levelled to -14 LUFS |
| `NAME_vertical.mp4` | The same edit in 9:16 (1080x1920) for Shorts, Reels and TikTok |

Your original videos are never changed.

### Install (once)

You need Python 3.8 or newer and ffmpeg.

- Mac: `brew install ffmpeg`
- Windows: `winget install Gyan.FFmpeg` (then open a new terminal)
- Linux: `sudo apt install ffmpeg`

### Use

Edit everything in `input/` (on Windows, type `python` instead of `python3`):

```bash
python3 autoedit.py
```

Keep it running and edit each new video as it arrives:

```bash
python3 autoedit.py --watch
```

### Adjust

| Problem | Try |
|---|---|
| Pauses are left in (noisy room) | `--noise -25` |
| Quiet words are cut off | `--noise -45` |
| Cuts feel too tight | `--padding 0.3` |
| Only cut long pauses | `--min-silence 1.5` |
| Vertical copy should fill the screen | `--vertical crop` |
| No vertical copy | `--vertical off` |

Finished videos are skipped, so add `--force` when you change a setting.
Run `python3 autoedit.py --help` for every option.

### Test

```bash
python3 -m unittest discover tests
```
