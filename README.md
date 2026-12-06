# Duped

Duped is a local macOS app for finding duplicate files, previewing copies and reviewing what to keep before moving files.

## Requirements

- macOS and Python 3.9 or later
- `fclones` for duplicate scans
- `ffmpeg` and `ffprobe` for video previews

With Homebrew, install the scan and preview tools with `brew install fclones ffmpeg`.

## Run Duped

Double-click `Start Duped.command` in Finder. You can also open Terminal in the Duped folder and run:

```sh
python3 server.py
```

Open `http://127.0.0.1:8787` in your browser. Duped listens only on loopback. Press Ctrl-C in the terminal to stop it.

Choose folders or mounted volumes to scan, then review each group before moving copies. The folder priority list starts empty. Add paths under **Folder priority rules** to tell Smart Select which locations to prefer when keeping a copy.

## File moves and local storage

- **Move Selected to _dupes_review** moves files into `_dupes_review` at the source volume's root for mounted volumes or in your home folder for other files. Duped preserves the relative folder structure.
- **Restore** in the **Restore Ledger** returns a quarantined file to its original path. If that path is occupied, you can restore under a different name.
- **Trash** sends selected copies to macOS Trash. Use Finder to recover them from there.

Duped stores settings, its last scan, thumbnail cache and the restore ledger in `~/.gemini/duped/`. Keep the ledger if you still need to restore quarantined files.

## Tests

Run from the Duped folder. Node.js is needed for the preview keyboard test.

```sh
python3 -B -m unittest -v test_server.py
```

## License

[GNU GPL v3.0](LICENSE) (see `NOTICE` for branding).
