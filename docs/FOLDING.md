# Folding (0.24)

Smart Layer reads the mill's **paper folding/cutting forms** from photos and reconciles each roll against the ERP
production and the scoreboard — so the owner only looks at the rolls that don't add up, and the folder fixes his own
entries. The module is **off by default** and nothing it does is ever written back to the ERP or the owner's sheet.

## The flow

```
WhatsApp photo ─▶ owner's Apps Script ─▶ Google Drive folder
                                             │  (Smart Layer polls every 5 min, on the live sync)
                                             ▼
   drive.poll ─▶ ocr.read_photo (Gemini) ─▶ folding_readings ─▶ rolls.assemble + 7 checks ─▶ folding_rolls
                                                                               │
                        auto-accept (nobody sees it)  ◀──────────────┬─────────┘
                        owner review (problem rolls)  ◀──────────────┤
                        folder "Roll differences"     ◀──────────────┘
```

- **A roll** = one loom's cut. On a 3-panel loom it is the P.S, TK and R.S forms whose cut times are within an hour;
  on a wide loom it is one form. The expected number of sides comes from the beam's panel count (`bwidth`) in the ERP.
- **The ERP roll** = the sum of that loom-date's **A + B** shift `total_mtr` (from `fold_production` / `WV_PROD_V`).
- **Pairing** a roll to its ERP entry: the nearest unpaired entry within **−1 / +2 days** (month-end cuts are booked on
  the previous month's last day), never across the next cut.
- **The scoreboard** gives an independent metre count from the previous cut to this one (all widths).

## The checks

1. Each form's pieces add up to its TOTAL box (± `total_tol_m`).
2. Forms total = the ERP roll (± `erp_tol_m`). Grades are not compared.
3. The ERP roll is not below the scoreboard by more than `scoreboard_tol_pct` %.
4. A roll's "last cut" matches the previous roll's cut.
5. No duplicate forms (same photo, or same loom + date + side + pieces).
6. A cut with no form (scoreboard metres since the last roll over `missing_roll_pct` % of the loom's median roll).
7. A roll with no ERP entry after a day, or an ERP roll with no forms after a day.

A roll that passes everything is **auto-accepted**. The rest go to the owner (the richer review) or the folder (the
metre/ERP differences he resolves himself).

## Who sees what

- **Owner** — the **Weaving → Folding** tab: tiles (rolls / auto-accepted / need you / metres), the loom-wise rolls
  table (forms vs ERP vs scoreboard, flags), a per-roll piece grid, and **Accept** / **Re-read** actions.
- **Folder ("FOLDING")** — the `/folding` **Roll differences** screen (production role, metres only, no names or
  money): forms vs ERP per roll, and three actions — *I fixed the ERP* (the row clears at the next sync when it
  matches), *ERP is right — reading is wrong* (a note goes to the owner), *Form missing — photo resent*.

## Setup

1. `pip install google-genai google-api-python-client google-auth` on the Folding PC.
2. Put the Gemini key in the `.env` next to `config.toml`: `GEMINI_API_KEY=...`.
3. A Drive **service account** (Viewer) JSON; share the forms folder with it.
4. Fill in `[folding]` in `config.toml` (see `config.example.toml`): `enabled`, `drive_folder`, `credentials_file`,
   `valid_looms`, and either `users` or a `token` for the folder's screen.
5. One-time import of the approved history: `SmartLayer.exe folding --import "Piece Log.csv"` (export the sheet's
   **Piece Log** tab from Drive as .csv or .xlsx). After that the sheet is a read-only archive.

The pipeline then runs on every 5-minute live sync; `SmartLayer.exe folding` runs one tick by hand.

## Notes

- The OCR prompt (form layout, the "198-4" sixteenths notation, valid looms) lives in `[folding].ocr_prompt` so a mill
  can tune it; `{VALID}` is filled from `valid_looms`. A form is read once and only re-read (with a hint) if its roll
  fails the sum check. A model refused for quota is skipped for a few hours.
- Oracle stays read-only. The grade metres, panel count and set come from the ERP; the piece lengths come only from
  the forms.
