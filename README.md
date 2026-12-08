# bingecone

Binge a folder of episodes in VLC: plays them in order, continues where you
left off, and can skip intros and end credits. Everything runs on your machine.
One Python file, Linux and Windows.

```console
$ bingecone -l ~/Shows/Season1
 ✓  1. Show S01E01.mkv   [intro 4:30-5:30  credits 35:38]
 ▶  2. Show S01E02.mkv   [intro 2:10-3:10  credits 41:02]
    3. Show S01E03.mkv
```

## Features

- **Episode order**: natural sort, so `E2` comes before `E10`.
- **Continue**: reads VLC's own history. A half-watched episode is reopened; a
  finished one moves you to the next. No separate database to keep in sync.
- **Skip intros** (opt-in): finds the audio that neighbouring episodes share.
- **Skip credits** (opt-in): a local [Ollama](https://ollama.com) vision model
  finds where credits start, then VLC moves to the next episode, or jumps to the
  post-credits scene if there is one.

## Requirements

| What | Needed for | Linux | Windows |
|---|---|---|---|
| Python 3.9+ | everything | yes | yes |
| VLC 3 | everything | yes | yes |
| ffmpeg | auto-skip | yes | yes |
| numpy | skipping intros | yes | yes (installer adds it) |
| playerctl | auto-skip | yes | not used |
| Ollama + vision model | skipping credits | optional | optional |

## Setup: Linux

1. Install the dependencies.

   ```sh
   # Arch
   sudo pacman -S python vlc vlc-plugins-all ffmpeg playerctl python-numpy
   # Debian / Ubuntu
   sudo apt install python3 vlc ffmpeg playerctl python3-numpy
   ```

2. Clone and install.

   ```sh
   git clone https://github.com/shivangrathore/bingecone.git
   cd bingecone
   ./install.sh
   ```

   This links `~/.local/bin/bingecone` to the clone (so `git pull` updates it)
   and adds two "Open With" entries for folders and videos.

## Setup: Windows

1. Install the dependencies (PowerShell):

   ```powershell
   winget install Python.Python.3.13
   winget install VideoLAN.VLC
   winget install Gyan.FFmpeg      # only for auto-skip
   winget install Git.Git
   ```

2. Open a **new** PowerShell window, then:

   ```powershell
   git clone https://github.com/shivangrathore/bingecone.git
   cd bingecone
   powershell -ExecutionPolicy Bypass -File install.ps1
   ```

   This copies bingecone to `%LOCALAPPDATA%\Programs\bingecone`, adds it to your
   PATH and adds right-click entries for folders and videos (on Windows 11 they
   are under **Show more options**). No admin rights needed. Run the installer
   again after `git pull`.

## Setup: skipping credits (optional)

Install [Ollama](https://ollama.com/download), then:

```sh
ollama pull qwen2.5vl:7b
```

You don't need to keep Ollama running. If it is installed but off, bingecone
starts `ollama serve` when there is an episode to analyse and stops it when the
analysis is done. A server that is already running is used and left alone. Set
`BINGECONE_OLLAMA=off` to never start it, or to the path of the `ollama` program
if it isn't found.

The model is about 6 GB. Without it, intro skipping still works. To use another
vision model, pass `--model NAME` or set `BINGECONE_MODEL`.

## Usage

```
bingecone                  continue in the current folder
bingecone DIR              continue in DIR
bingecone DIR 3            start from the 3rd video
bingecone FILE             start from FILE, then the rest of its folder
bingecone -l [DIR]         list videos and show where it would start
bingecone -p [DIR]         write DIR/playlist.m3u
bingecone -s [DIR|FILE]    play and skip intros and credits
bingecone --scan [DIR]     analyse now and print what would be skipped
```

The first `-s` run on a season analyses in the background while you watch,
current episode first. Results are cached, so later runs skip straight away. Run
`--scan` beforehand to have everything ready. Each skip happens once per episode:
seek back into an intro and it plays.

## Cold start

What happens the first time you run `bingecone -s` on a season, with nothing
cached and Ollama not running:

1. VLC opens and plays straight away. Analysis runs in the background.
2. **Intros** for the whole folder are found first.
3. **Ollama** is started (`ollama serve`), only because there are episodes
   without cached credits. The first frame sent loads the model into memory.
4. **Credits** are analysed one episode at a time, starting with the one you are
   watching.
5. Ollama is stopped again, and the results are cached. Later runs need neither
   the analysis nor Ollama.

Rough timings for an 8-episode season on a desktop with a GPU (CPU only is much
slower):

| Step | Time |
|---|---|
| Intros, whole season | 4 s |
| Ollama server start | 1 s |
| Credits, per episode (the first includes loading the model) | about 13 s |

What you may notice on that first run:

- An intro right at the start of the episode plays for a few seconds before it
  is skipped.
- Closing VLC stops the analysis. The remaining episodes are done next time.
- A model you haven't pulled is not downloaded for you: credits are not
  analysed and `watch.log` shows the `ollama pull` command.

To have everything ready before you sit down, run `bingecone --scan DIR`.

## How it works

- **Continue** reads the `RecentsMRL` section of VLC's Qt settings. VLC writes
  it when it closes, and its "recently played" option must stay on.
- **Intro** detection fingerprints the first 10 minutes of audio and looks for a
  15 s to 3 min stretch shared with other episodes. It needs 2+ episodes.
- **Credits** detection asks the vision model about frames walking back from the
  end, then narrows the start to about a second. The last episode's credits are
  left to play.
- **Control**: Linux uses MPRIS (`playerctl`). Windows starts VLC with its web
  interface bound to `127.0.0.1` and a random one-time password.

## Limits

- Windows: no "skipped" notifications, and `-s` always opens its own VLC window.
- Detection is heuristic. Check a season with `--scan` if a skip looks wrong.

## Troubleshooting

| Problem | Check |
|---|---|
| Nothing is skipped | `watch.log` in `~/.cache/bingecone` or `%LOCALAPPDATA%\bingecone` |
| `VLC not found` | set `BINGECONE_VLC` to the full path of the VLC program |
| `credits off (...)` | pull the model; if Ollama won't start, see `ollama.log` in the cache folder |
| Always starts at episode 1 | enable VLC's recently played list, and close VLC normally |

## Uninstall

```sh
./install.sh --uninstall                                             # Linux
powershell -ExecutionPolicy Bypass -File install.ps1 -Uninstall      # Windows
```

## Development

```sh
python -m unittest discover -s tests -v
```

Tests run on Linux and Windows in CI, including against a headless VLC.

## License

[MIT](LICENSE)
