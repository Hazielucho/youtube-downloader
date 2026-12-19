# YouTube Terminal Downloader

A lightweight, interactive Python terminal tool for downloading YouTube videos and audio in your chosen format and quality.

## Features

- **Dynamic format detection** — Inspects each video and lists all available formats (`mp4`, `webm`, `mp3`, `m4a`, etc.).
- **Qualities sorted lowest to highest** — Lists video resolutions from `144p` up to `1080p`/`4K` (with FPS and estimated file size), and audio bitrates from `64 kbps` to `320 kbps` for MP3 or native stream bitrates for `m4a`/`webm`.
- **Custom filenames** — Prompts for the output filename (or press `Enter` to use the sanitized video title), with overwrite protection.
- **Automatic save folder** — Creates a `Saved Videos` folder right next to `downloader.py` regardless of where you run the script from.
- **Automatic dependency version check** — On startup, checks installed versions of all packages in `requirements.txt` (including `yt-dlp-ejs` and `deno`) against PyPI and offers to upgrade outdated dependencies automatically via `pip`.
- **Zero manual tool setup** — Bundles FFmpeg (`imageio-ffmpeg`) for HD video/audio merging & MP3 conversion, and Deno (`yt-dlp[default,deno]`) for YouTube's JavaScript challenges.

## Requirements

- **Python 3.10+**

## Installation

1. Clone the repository:
   ```bash
   git clone https://github.com/<your-username>/youtube-downloader.git
   cd youtube-downloader
   ```

2. Create and activate a virtual environment:

   **Windows (PowerShell):**
   ```powershell
   py -m venv .venv
   .\.venv\Scripts\Activate.ps1
   ```

   **macOS / Linux:**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. Install dependencies:
   ```bash
   pip install -r requirements.txt
   ```

## Usage

Run the script from your terminal, VS Code, or Visual Studio:

```bash
python downloader.py
```

*(Or on Windows without activating the virtual environment: `.\.venv\Scripts\python.exe downloader.py`)*

### Example Session

```text
==================================================
         YouTube Terminal Downloader
==================================================

Checking dependencies...
  Checking version of: yt-dlp ... 2026.12.12 (up to date)
  Checking version of: yt-dlp-ejs ... 0.9.0 (up to date)
  Checking version of: deno ... 2.9.9 (up to date)
  Checking version of: imageio-ffmpeg ... 0.8.2 (up to date)

Save folder: .../youtube-downloader/Saved Videos
FFmpeg:      Available (HD video merging & MP3 enabled)
JS Runtime:  Available (deno)

Enter YouTube URL (or 'q' to quit): https://www.youtube.com/watch?v=...

Available Formats:
  1. mp4   (Video + Audio) - 144p to 1080p (6 qualities)
  2. webm  (Video + Audio) - 144p to 1080p (6 qualities)
  3. mp3   (Audio only   ) - 64 kbps to 320 kbps (5 qualities)
  4. m4a   (Audio only   ) - 48 kbps to 128 kbps (2 qualities)
  5. webm  (Audio only   ) - 50 kbps to 160 kbps (3 qualities)

Select a format (1-5, or 'c' to cancel): 1

Available Qualities for MP4 (Video + Audio) [lowest -> highest]:
  1. 144p       (30fps | ~6.6 MB)
  2. 240p       (30fps | ~9.7 MB)
  3. 360p       (30fps | ~15.6 MB)
  4. 480p       (30fps | ~20.0 MB)
  5. 720p       (30fps | ~31.0 MB)
  6. 1080p      (30fps | ~77.0 MB)

Select a quality (1-6, 'b' to go back, or 'c' to cancel): 6

Enter file name to save as (press Enter for 'Example Video', 'b' to go back, or 'c' to cancel): my_video
```

Your downloaded file will be saved in `Saved Videos/my_video.mp4`.

## Project Structure

```text
youtube-downloader/
├── downloader.py      # Main interactive CLI script
├── requirements.txt   # Python dependencies (yt-dlp[default,deno], imageio-ffmpeg)
├── .gitignore         # Excludes Saved Videos/, .venv/, and Python caches
├── .gitattributes     # Enforces consistent LF line endings across Windows/macOS
├── LICENSE            # MIT License
└── README.md          # Documentation
```

## Disclaimer

This project is intended for personal and educational use. Please respect YouTube's Terms of Service and copyright laws when downloading content.
