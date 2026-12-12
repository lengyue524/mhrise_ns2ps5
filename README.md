# MHRise NS → PS5 Save Converter

Convert Nintendo Switch (NS) *Monster Hunter Rise* save data to PlayStation 5
(PPSA08035) format. The output was verified in-game on PS5: converted saves load
with the correct hunter, quest progress, and equipment.

## Features

- Converts the system volume (`data00-1.bin`) and one hunter slot
  (`data00<n>Slot.bin`) from a Switch save export to PS5 format.
- Schema-aligned merge onto a decrypted PS5 template save: short arrays are
  padded to template length and foreign classes are replaced with template
  placeholders, so the result matches the PS5 save schema exactly.
- Automatic hunter-slot summary alignment (e.g. a Switch slot-2 hunter is
  remapped to PS5 slot 1 and the system-save summary is swapped accordingly).
- Item-box fix for newer Switch saves: item IDs that do not exist in the PS5
  item catalog crash the PS5 loader, so unproven IDs are replaced with the
  empty-slot sentinel and the auxiliary field is zeroed. IDs proven to load on
  PS5 are listed in [`proven_item_ids.json`](proven_item_ids.json) and are
  always kept.
- Repacks the PS5 `DSSS` container (MurmurHash3 checksum) and self-verifies
  (reparse + checksum) before writing output.
- Pure Python standard library — nothing to `pip install`.

## Requirements

- Windows with Python 3.10 or newer (`python` on PATH).
- **Your own decrypted PS5 save export**, used as the template (the
  `PPSA08035` directory containing the `sdimg_SAVESERVICE-*` volumes).
  Export/decrypt one of your own PS5 saves with your PS5 save tool and pass
  that directory via `--template`. The tool does not search for a template
  automatically and does not bundle one — there is no template to download,
  because the template is your own PS5 save structure.

## Usage

Double-click `run_convert.bat` and enter the path of the Switch save export
directory (the folder containing `data00-1.bin` and `data00<n>Slot.bin`).

Or from the command line:

```bat
python ns2ps5.py --ns-dir "D:\Saves\CoolMoon" --template "D:\PS5\PPSA08035_saves_dec\PPSA08035"
python ns2ps5.py "D:\Saves\怪物猎人曙光 毕业存档\MHR SB" ^
    --template "D:\PS5\PPSA08035_saves_dec\PPSA08035" ^
    --out "D:\out_sb" --ns-slot 2
```

`--template` is required: point it at the decrypted PS5 save directory you
exported yourself. Omitting it is an error — the converter never guesses a
template location and never ships one.

### Options

| Option | Description |
| --- | --- |
| `ns_dir` / `--ns-dir` | Switch save export directory (required) |
| `--template` | **Required.** Your own decrypted PS5 save export directory (the merge template). Never auto-detected; no template is bundled |
| `--out` | Output directory (default: `<ns-dir name>_ps5` next to the source) |
| `--ns-slot 1\|2\|3` | Source hunter slot (auto-detected if omitted) |
| `--target-slot 1` | PS5 target hunter slot (default `1`) |
| `--no-filter` | Disable the item-box cleanup (**not recommended**: unproven IDs can crash the game while loading) |
| `--proven-ids <file>` | Proven-ID list (default: `proven_item_ids.json` next to the script) |

## Output

```
<out>\core\data00-1.bin
<out>\core\data00<n>Slot.bin
<out>\PPSA08035_dec\PPSA08035\   (full decrypted tree; only the system and target hunter volumes are replaced)
```

Import `PPSA08035_dec` with your PS5 save tool by volume. **Back up your
existing PS5 saves before importing.** Album (photo) and guild-card volumes
are copied from the template unchanged.

## How it works

1. **System save** — hunter-slot summaries are aligned to the target slot,
   then the save is merged onto the PS5 template (platform fields and the
   per-class version field are always preserved from the template).
2. **Hunter save** — schema-aligned merge onto the template hunter save.
3. **Item-box cleanup** — in the item-box entry, item IDs outside the proven
   set are set to the empty sentinel (`-1`) and the auxiliary field is zeroed
   (original slot positions are preserved).
4. **Packing** — PS5 `DSSS` container with MurmurHash3 (seed `0xFFFFFFFF`),
   followed by reparse/checksum self-verification.

### Verification

Outputs are byte-identical to conversions that were tested in-game on PS5 for
three Switch saves: a Sunbreak endgame save (slot 1), a Sunbreak graduation
save (slot 2), and a base-game graduation save (slot 2).

## Notes & limitations

- Only the system and hunter volumes are converted; photo/album volumes are
  not migrated.
- With the item-box filter enabled (default), items whose IDs are not in the
  proven set are removed from the item box. Quest progress and hunter rank
  are unaffected.
- If the source directory contains several hunter slots, use `--ns-slot` to
  pick the one to convert.

## Disclaimer

Fan-made tool for personal save migration, not affiliated with Capcom.
Use at your own risk and always keep a backup of your original saves.
