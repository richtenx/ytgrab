# ytgrab

An interactive command-line wrapper around [yt-dlp](https://github.com/yt-dlp/yt-dlp) for downloading
YouTube videos and audio that you're allowed to download. Built for Windows 11 / PowerShell first, and it also
works on macOS and Linux. It uses only the Python standard library and runs the `yt-dlp` and `ffmpeg` programs.

ytgrab does not bypass DRM or any access restriction. The optional cookies setting only lets yt-dlp use your own
signed-in browser session, for videos your own account is already allowed to watch.

## Install on Windows

All commands are for PowerShell. Open it from the Start menu (search "Terminal" or "PowerShell").

**1. Install Python 3.10 or newer.**

```powershell
winget install Python.Python.3.12
```

Or download it from [python.org](https://www.python.org/downloads/windows/). If you use the installer, tick
**"Add python.exe to PATH"** on the first screen.

**2. Install yt-dlp, ffmpeg and Deno.** Current yt-dlp needs a JavaScript runtime (Deno) for YouTube.

```powershell
winget install yt-dlp.yt-dlp      # usually pulls in ffmpeg and Deno too
winget install Gyan.FFmpeg        # only if ffmpeg is still missing
winget install DenoLand.Deno      # only if Deno is still missing
```

**3. Close PowerShell and open it again**, so the new programs are on PATH. Then check them:

```powershell
python --version      # Python 3.10 or newer
yt-dlp --version      # e.g. 2026.12.06
ffmpeg -version       # first line starts "ffmpeg version"
deno --version        # optional but recommended
```

If yt-dlp is installed as a Python package instead (`python -m pip install yt-dlp`), that works too: ytgrab falls back
to `python -m yt_dlp`.

**4. Get ytgrab.** Put the `ytgrab` project folder somewhere permanent, for example `C:\Users\<you>\ytgrab`, and
go into it:

```powershell
cd $HOME\ytgrab
```

**5. Run it**, either straight from the folder:

```powershell
python -m ytgrab
```

or install the `ytgrab` command once and run it from anywhere:

```powershell
python -m pip install -e .
ytgrab
```

If `ytgrab` is "not recognized" after installing, Python's Scripts folder isn't on PATH. Use `python -m ytgrab`
instead, which always works.

## Using it

When it starts, ytgrab checks that yt-dlp and ffmpeg are present and shows the yt-dlp version. If your yt-dlp is
more than 30 days old, it offers to update it (see [Updates](#keeping-yt-dlp-up-to-date)). Then it asks:

1. **Destination folder.** It's created if missing. Quotes from drag-and-drop are fine. Folder names that Windows
   doesn't allow (with `< > : " | ? *`) are rejected with a clear message, and you're asked again.
2. **Cookies.** "No cookies" (the default) or a browser. Only needed for videos that require signing in. Picking a
   browser offers to open it so you can sign in, then checks that the cookies work. See
   [Cookies](#cookies-age-restricted-and-members-only-videos).
3. **URL.** A video, Short, playlist or channel URL. It's checked offline first, then looked up with yt-dlp, which
   shows the title, channel and number of videos. If there are more than 10 videos, it asks you to confirm.
   - A channel URL downloads the channel's **Videos** tab. For Shorts or live streams, paste the `/shorts` or
     `/streams` URL.
   - For a `watch?v=…&list=…` link, it asks whether you want just that video or the whole playlist.
4. **Type.** Video with audio, or audio only. Audio only offers M4A (AAC), MP3 or Opus.
5. **Max video quality** (video only). 144p, 360p, 720p, 1080p, 1440p or 2160p. It picks the best stream that isn't
   taller than your choice, falling back to lower qualities, and outputs MP4.
6. **Speed.** Uncapped, 12 MB/s or 3 MB/s (`--limit-rate 12M` / `3M`; yt-dlp's M means MiB). Then **parallel
   fragments** (1–4, default 1); see [Rate limiting](#rate-limiting-and-temporary-blocks).
7. **Subtitles** (video only). None, uploaded subtitles only, or uploaded with YouTube's auto-generated captions as
   a fallback. Then a language code (default `en`).
   - The code is matched exactly, so enter `en-GB` for that variant. Machine translations such as "English from
     Japanese" are never picked up.
   - Subtitles are embedded in the MP4 as a selectable track. No separate `.vtt` files are left behind. A video with
     no subtitles in that language is still saved, just without them.
8. **Single-video location** (single videos only). The destination folder itself, or a subfolder named after the
   channel.

At each prompt, press Enter to accept the default shown, or type a number. Invalid input is asked again. Press
Ctrl+C to quit.

All answers are saved as defaults in `%APPDATA%\ytgrab\config.json` (including the cookie browser and the number
of fragments). If that file gets damaged, ytgrab ignores the bad values and uses the built-in defaults.

## Pause, resume and interrupted downloads

While a download is running:

| Key | Effect |
| --- | --- |
| **P** | Pause. yt-dlp is stopped and the partial `.part` files stay on disk. |
| **R** | Resume. yt-dlp starts again and continues the `.part` files where they stopped. |
| **Ctrl+C** | Stop cleanly. The job is saved, and ytgrab prints how to resume and exits. |

How it works:

- **Pausing** stops yt-dlp and everything it started, using `taskkill /T` on Windows. The winget `yt-dlp.exe` is a
  launcher with a child process, so stopping only the top process would let the download carry on.
- **Resuming** restarts yt-dlp with `--continue` and the exact format it picked the first time (for example
  `-f 137+140`), so it reuses the same `.part` files instead of starting from zero. If that format has disappeared,
  yt-dlp chooses again.
- A merge or conversion that's already running can't be paused. It only takes a moment, and ytgrab says so.
- Keys work only in an interactive console. If input is piped in, there's no pause key.

**Unfinished jobs.** Each job is saved to `ytgrab_unfinished_job.json` in the destination folder: the URL, your
choices, the folder, the list of videos and each video's status. It's written when the job starts and after every
video, so a job survives Ctrl+C, a network drop, a rate-limit stop, a closed window or a crash. It's deleted once
nothing is left to download.

On the next run, ytgrab looks for an unfinished job in the last-used folder, and in any other folder you enter at
step 1. If it finds one, it shows what's left and offers:

1. **Resume it** (the default). ytgrab asks the cookies question again (so you can switch browser after a block),
   then downloads only the videos that haven't finished, continuing any `.part` files.
2. **Discard it.** Deletes that job's `.part`/`.ytdl` files and the state file, and logs the unfinished videos as
   failed ("Discarded unfinished download").

## Rate limiting and temporary blocks

YouTube limits how fast one connection may download. ytgrab is polite by default:

- **One video at a time.** Videos in a batch are always downloaded one after another.
- **Delays in playlists and channels.** Each video waits a random 3–10 seconds first, and yt-dlp waits 1 second
  between its own web requests (`--sleep-interval 3 --max-sleep-interval 10 --sleep-requests 1`). Single videos
  don't wait.
- **Parallel fragments (`-N`), default 1, at most 4.** Some videos arrive as many small fragments; `-N 2`–`4`
  downloads several at once. Most YouTube downloads aren't fragmented, so it often makes no difference, and more
  connections make blocks more likely. Leave it at 1 unless you have a reason.

**When YouTube blocks anyway.** If yt-dlp reports `HTTP Error 429: Too Many Requests` or *"Sign in to confirm you're
not a bot"*, ytgrab doesn't fail every remaining video. It pauses the whole batch and tries the same video again
after **1 minute**, then **5 minutes**, then **15 minutes**, with a countdown on screen (Ctrl+C stops and saves).
Any successful video resets the waits back to 1 minute. These waits don't count as the normal retries.

If the block is still there after the 15-minute wait, ytgrab **stops cleanly**: the job is saved, and it tells you
to:

- wait an hour or two, then run ytgrab again and choose **Resume it**;
- or try **cookies** (step 2) — a signed-in session often gets past the "not a bot" check;
- and make sure yt-dlp is up to date.

Finished videos are in `download_archive.txt`, so nothing is downloaded twice, even if you start the same playlist
or channel from scratch. Exit code 3 means "stopped because YouTube is blocking".

> **Note:** very large batches (hundreds of videos, whole channels) can still trigger temporary blocks, even with
> these delays. That's YouTube protecting itself, not a bug. Splitting the work over several sessions helps.

## Cookies (age-restricted and members-only videos)

Some videos need a signed-in account: age-restricted videos, members-only videos of channels you're a member of,
and your own private or unlisted playlists. At step 2 you can let yt-dlp read your YouTube sign-in from a browser
(`--cookies-from-browser <browser>`). The choice is saved as your default.

- **Use it only for content your own account may legitimately access.** It doesn't unlock anything your account
  can't already watch, and ytgrab never gets around DRM or other restrictions. Members-only videos of channels
  you're not a member of stay skipped.
- **ytgrab never asks for, reads or stores your password.** You sign in on youtube.com in the browser itself.
- **Firefox works most reliably on Windows.** Chrome, Edge and other Chromium browsers lock their cookie file while
  open, and recent versions encrypt cookies in a way yt-dlp often can't read.

**Setting it up.** When you pick a browser for the first time:

1. ytgrab asks *"Open Firefox now so you can sign in to YouTube? [Y/n]"* (Enter = yes) and opens **that** browser
   at https://www.youtube.com — not your default browser. It looks for the browser in its standard install folders
   (`Program Files`, `Program Files (x86)`, `%LOCALAPPDATA%`), then in the Windows registry (*App Paths* and the
   list of installed browsers), then by name through Python's `webbrowser` module. If it can't find it, it says so
   and goes straight on to the check.
2. You sign in, then **close the browser completely, including its icon in the system tray**, and press Enter.
   Browsers only write a new sign-in to disk when they close, and Chromium-based browsers lock their cookies
   while running.
3. ytgrab checks the cookies: yt-dlp reads them (`--cookies-from-browser`) and ytgrab looks for YouTube's login
   cookies. This takes a few seconds and uses no network. It reports either success or a plain-English reason:
   - **browser still open** — close it completely (for Edge, also turn off *Startup boost* and *Continue running
     background extensions and apps* in Settings › System and performance);
   - **cookies can't be decrypted** — common with recent Chrome and Edge; try Firefox;
   - **not signed in** — sign in to YouTube in that browser;
   - **not found** — the browser isn't installed or has never been opened.
4. If the check fails, you can **try again** (it offers to open the browser again), **pick a different browser**,
   or **continue without cookies**.

**Later runs.** The browser is remembered as your default. Once its check has passed, ytgrab doesn't offer to
open it again; it just re-checks the cookies quickly before continuing. It offers to open the browser again if:

- the check fails;
- a download fails because the cookies can't be read;
- or you pick the extra menu option *"Firefox - sign in again"*.

**What is stored.** ytgrab only saves the browser's name and whether its check passed (in `config.json`).
During the check, yt-dlp copies the browser's cookies to a temporary file. ytgrab reads only the **names** of the
youtube.com cookies (never the values, and nothing for other sites) and deletes the file immediately. For
downloads, yt-dlp reads the cookies from the browser itself each time.

If cookies stop working mid-batch, ytgrab stops, says why, and saves the job. When this happens while looking up a
URL, it offers to continue without cookies. If videos were skipped as *Members-only* or *Age-restricted* while
cookies were off, the summary suggests turning them on.

## Keeping yt-dlp up to date

YouTube changes often and old yt-dlp versions stop working. yt-dlp's version number is its release date, so at
startup ytgrab checks it. If it's 30 or more days old, ytgrab offers to run `yt-dlp -U` (Enter = yes). To update by
hand:

```powershell
yt-dlp -U                          # works for the standalone yt-dlp.exe
winget upgrade yt-dlp.yt-dlp       # if yt-dlp -U says to use your package manager
python -m pip install -U yt-dlp    # if yt-dlp is installed as a Python package
```

If errors look like yt-dlp is out of date for YouTube's current site ("Unable to extract …", "nsig extraction
failed", "please report this issue"), the summary suggests updating.

## Errors, retries and skipping

**Unavailable videos are skipped.** A video that can't be downloaded doesn't stop the batch. ytgrab logs it with
status `skipped` and the reason, and moves on without retrying. The reasons it recognises are:

- Private video
- Deleted or removed (including terminated accounts)
- Region-blocked
- Members-only
- Age-restricted (sign-in required)
- Blocked (copyright claim)
- Not available yet (premiere or upcoming live)
- Unavailable

Playlist entries that YouTube already lists as `[Private video]` or `[Deleted video]` are skipped without contacting
YouTube.

**Other failures are retried.** ytgrab makes 3 attempts in total, waiting 5 s and then 10 s between them. A retry
continues any `.part` file. If the last attempt still fails:

- **Network problems** (timeouts, DNS failures, dropped connections) stop the batch and keep the job for resuming.
  yt-dlp also retries a dropped connection about 10 times on its own, so this can take a few minutes. Press Ctrl+C
  to stop sooner.
- **A video that left a `.part` file** (for example, an HTTP 403 partway through) stays pending, so it's tried again
  on resume. The rest of the batch carries on.
- **Anything else** is logged as `failed` with yt-dlp's error message. For common causes (disk full, path too long,
  access denied, ffmpeg missing) a plain-English hint is printed under it.

Rate limits and cookie problems are handled separately; see above.

**Summary.** At the end of a run, ytgrab prints how many videos succeeded and the total size, the failures with
their reasons, and the skips grouped by reason:

```
Summary
  Succeeded: 12  (1.4 GiB downloaded)
  Failed:    1
    - Some video: Postprocessing: Conversion failed!
  Skipped:   40
    - 2 x Private video
    - 1 x Region-blocked
    - 37 x already downloaded (in download_archive.txt)
  Waited for YouTube's rate limit 1 time(s)
```

**Unexpected problems.** If ytgrab itself hits a bug, it doesn't dump a traceback. It prints a short message, writes
the details to `%APPDATA%\ytgrab\error.log`, and the unfinished job is still there to resume.

## Duplicate skipping (download archive)

Every finished download is recorded by yt-dlp in `download_archive.txt` in the destination folder, one
`youtube <id>` line per video (`--download-archive`). On the next run, any video listed there is skipped before
yt-dlp is even started, so re-running a playlist or channel downloads only the new videos.

The archive covers the whole destination folder, whichever subfolder a video went into. To download a video again,
delete its line from the archive. Archive skips aren't written to the CSV log (so re-checking a large channel
doesn't flood it); they're counted in the summary instead.

## Output

**Folders.** Downloads are sorted into subfolders of the destination:

| You download | Files go to | File names |
| --- | --- | --- |
| A channel | `<destination>\<channel name>\` | `Title [id].mp4` |
| A playlist | `<destination>\<playlist name>\` | `01 - Title [id].mp4`, `02 - …` (playlist position) |
| A single video | `<destination>\`, or `<destination>\<channel name>\` (step 8) | `Title [id].mp4` |

- Folder names have Windows-illegal characters replaced with `_`, are limited to 80 characters, and avoid reserved
  names like `CON`.
- File numbers have at least two digits, padded to the length of the playlist (`001` for 100 or more videos).
- File names have illegal characters replaced and are limited to 120 characters.

**Metadata.** Every file (MP4, M4A, MP3 or Opus) gets the thumbnail as cover art, the title, the channel name (in
the "artist" tag) and the upload date (YYYY-MM-DD in the "date" tag). Windows Explorer, VLC and most music players
show these.

**Log.** `download_log.csv` gets one row per video: timestamp, title, channel, url, type, quality_or_format,
file_size_bytes, output_path, status (`success`, `failed` or `skipped`) and error.

- For skipped videos, the error column starts with the reason, e.g. `Private video: …`.
- ytgrab only ever appends to the log. If it's open in Excel, Windows locks it, so ytgrab warns you and carries on.
- No row is written for a pause, a stop that can be resumed, a rate-limit block or an archive skip.

**Files ytgrab creates**

| File | Where | What |
| --- | --- | --- |
| `config.json` | `%APPDATA%\ytgrab\` | Your saved defaults (including the cookie browser name and whether its check passed) |
| `error.log` | `%APPDATA%\ytgrab\` | Details of unexpected errors (only if one happens) |
| `download_log.csv` | destination folder | One row per video |
| `download_archive.txt` | destination folder | IDs of finished videos |
| `ytgrab_unfinished_job.json` | destination folder | The job to resume (deleted when done) |
| `*.part`, `*.ytdl` | output folder | Partial downloads, kept for resuming |

**Other behaviour.** yt-dlp runs with `--ignore-config`, so your own yt-dlp config file doesn't change ytgrab's
behaviour, and with `--ignore-errors`, so an optional extra (a subtitle or the thumbnail) can't fail a video that
downloaded fine.

**Exit codes**

| Code | Meaning |
| --- | --- |
| 0 | Nothing failed (skips are fine) |
| 1 | Some videos failed, or the job stopped on a network or cookie problem |
| 2 | yt-dlp or ffmpeg is missing |
| 3 | Stopped because YouTube kept blocking (job saved) |
| 4 | Unexpected error (details in `error.log`, job saved) |
| 130 | You stopped it with Ctrl+C |

## Troubleshooting

| Problem | What to do |
| --- | --- |
| `python` opens the Microsoft Store or "not recognized" | Install Python (step 1) and reopen PowerShell. In *Settings → Apps → Advanced app settings → App execution aliases*, turn off the `python.exe` Store alias. |
| "yt-dlp was not found" / "ffmpeg was not found" | Install them (step 2) and **reopen PowerShell**. |
| Warning about a JavaScript runtime | `winget install DenoLand.Deno`, then reopen PowerShell. Without it some formats are missing. |
| `HTTP Error 429` / "confirm you're not a bot" | ytgrab waits and retries. If it stops, wait an hour or two and resume, or use cookies. |
| "Could not find Firefox on this PC" when opening it | Install it, or open it yourself, sign in, close it, and press Enter. |
| Cookie check: "not found" | That browser isn't installed or has never been opened. Pick another browser. |
| Cookie check: "still seems to be open" | Close every window **and** the tray icon. In Task Manager, end any remaining processes for that browser. |
| Cookie check: "can't be decrypted" | Use Firefox. Recent Chrome/Edge versions protect their cookies from other programs. |
| Cookie check: "not signed in" | Sign in on youtube.com in that browser (not just google.com), close it, and try again. |
| "Unable to extract …" or "nsig extraction failed" | Update yt-dlp: `yt-dlp -U`. |
| "Cannot use that folder" | Check the drive exists and you can write there (not `C:\Program Files`). |
| Log warning "Is it open in another program?" | Close `download_log.csv` in Excel. |
| P / R do nothing | Click in the PowerShell window first; keys only work in an interactive console. |

## Tests

The tests mock yt-dlp and never use the network:

```powershell
python -m unittest discover -s tests -t . -v
```

## Layout

| Module | Purpose |
| --- | --- |
| `ytgrab/cli.py` | Interactive flow, update offer, cookie prompt and sign-in flow, job loop (retries, rate-limit backoff, summary) |
| `ytgrab/urls.py` | YouTube URL validation and normalisation |
| `ytgrab/formats.py` | Choices and the yt-dlp format, speed, fragment, rate-limit, cookie, metadata and subtitle arguments |
| `ytgrab/ratelimit.py` | Backoff schedule for rate-limit blocks (1, 5, 15 minutes) |
| `ytgrab/browsers.py` | Finds and opens a specific browser (install folders, registry, `webbrowser`), checks if it's running |
| `ytgrab/cookies.py` | Cookie check: can yt-dlp read them, and is there a YouTube sign-in |
| `ytgrab/organize.py` | Subfolder names, playlist numbering, download-archive reading |
| `ytgrab/config.py` | Saved defaults (JSON in app-data), validated on load |
| `ytgrab/deps.py` | yt-dlp / ffmpeg / JS-runtime checks, install hints, version age and `yt-dlp -U` |
| `ytgrab/resolver.py` | Resolves a URL to its title, channel and list of videos (`--flat-playlist -J`) |
| `ytgrab/downloader.py` | Downloads one item, shows progress, pauses/resumes, classifies failures |
| `ytgrab/ytdlp.py` | Shared yt-dlp arguments, error cleanup and classification (network, unavailable, rate limit, cookies, outdated) |
| `ytgrab/jobstate.py` | Unfinished-job state file: save, load, delete, find partial files |
| `ytgrab/keys.py` | Non-blocking key listener (`msvcrt` on Windows, `termios` elsewhere) |
| `ytgrab/fsutil.py` | Atomic file writes |
| `ytgrab/csvlog.py` | Append-only CSV log |
| `ytgrab/prompts.py` | Numbered menus and validated input |
