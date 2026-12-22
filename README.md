# TipToi-Bookworm

A command-line tool to search the official Ravensburger catalog and download TipToi® audio files (`.gme`).

## How it works

The program loads the product catalog from the [Ravensburger TipToi audio files page](https://service.ravensburger.de/tiptoi%C2%AE/tiptoi%C2%AE_Audiodateien), then lets you search by product name or article number. If multiple links point to the same category page, the program loads it once and keeps the first title. Choose a result and confirm to download its audio file to the current working directory, or to the directory given with `--output-dir`.

Downloads use HTTPS and are restricted to Ravensburger domains (`ravensburger.cloud`, `ravensburger.de`, and `ravensburger.info`), including their subdomains. Redirects are checked against the same restriction. The catalog pages are loaded under the same rules: category links on other hosts or without HTTPS are skipped with a warning, and redirects are checked before they are followed. Requests that cannot connect, time out before the server responds, or receive a temporary server error (HTTP 429, 500, 502, 503, or 504) are retried up to four times with increasing delays; a download that breaks off midway is not retried.

Search results flag non-HTTPS links. If you select one, or a link with an unofficial or unreadable host, the program warns you and returns to search without asking for confirmation.

## Run

Requires Python 3.10 or later and an internet connection. From the repository directory:

```bash
python -m pip install -r requirements.txt
python bookworm.py
```

Enter a search term, select a result by number, and type `y` to confirm the download. If the file already exists, the program shows its path and asks `Overwrite? [y/N]` instead. Press Enter to keep the existing file or type `y` to replace it.

To save downloads somewhere other than the current directory, pass `-o` or `--output-dir`. The directory is created at download time if it does not exist:

```bash
python bookworm.py --output-dir ~/tiptoi
```

Enter `b` to return to search or `q` to quit. Unknown options are rejected with exit code 2. For help:

```bash
python bookworm.py --help
```

TipToi-Bookworm is neither offered nor supported by Ravensburger. tiptoi® is a registered trademark of Ravensburger.
