# TipToi-Bookworm

A command-line tool to search the official Ravensburger catalog and download TipToi® audio files (`.gme`).

## How it works

The program loads the product catalog from the [Ravensburger TipToi audio files page](https://service.ravensburger.de/tiptoi%C2%AE/tiptoi%C2%AE_Audiodateien), then lets you search by product name or article number. Choose a result and confirm to download its audio file to the current working directory.

Downloads use HTTPS and are restricted to Ravensburger domains (`ravensburger.cloud`, `ravensburger.de`, and `ravensburger.info`), including their subdomains. Redirects are checked against the same restriction.

If you select a link whose host cannot be parsed, the program skips it and returns to search without prompting for a download.

## Run

Requires Python 3.10 or later and an internet connection. From the repository directory:

```bash
python -m pip install -r requirements.txt
python bookworm.py
```

Enter a search term, select a result by number, and type `y` to confirm the download. If the file already exists, the program shows its path and asks `Overwrite? [y/N]` instead. Press Enter to keep the existing file or type `y` to replace it.

Enter `b` to return to search or `q` to quit. For help:

```bash
python bookworm.py --help
```

TipToi-Bookworm is neither offered nor supported by Ravensburger. tiptoi® is a registered trademark of Ravensburger.
