# media-manager

## Google Takeout import (`takeout/takeout_sort.py`)

Python 3.9+ and `exiftool` required. Resumable (state in `~/.takeout_sort/state.db`).

    python3 takeout/takeout_sort.py scan      # index zips, dedupe by CRC32+size, check existing library
    python3 takeout/takeout_sort.py run --limit-zips 2   # try a couple first
    python3 takeout/takeout_sort.py run       # everything; stops if the drive runs low on space
    python3 takeout/takeout_sort.py report    # albums.csv, undated.csv, safe_to_delete_zips.txt, ...
    python3 takeout/takeout_sort.py merge     # copy "Seagate new/sorted" into seagate1/sorted

Run `python3 takeout/takeout_sort.py -h` for the layout and options.
