# Public document-verification page (Google Apps Script)

This is the small **public** page that a document's QR code opens. It reads your private **Verification Log**
Google Sheet (which Smart Layer fills in automatically on each approval) and shows only a short confirmation —
"✓ Document Verified" with the document's type, number, date and who approved it, or **WITHDRAWN** / **CHANGED** /
**NOT FOUND**. It shows no quantities, no links and nothing from your ERP, and it runs entirely on Google — it never
connects to the mill computer or to Smart Layer.

You deploy this once. After that it needs no maintenance.

## What Smart Layer does automatically

On every approval, Smart Layer appends one row to the Verification Log sheet in your Google Drive:

| code | type | printed_no | date | approved_by | approved_at | status |
|------|------|-----------|------|-------------|-------------|--------|

- `code` is a random, unguessable value — it is what the QR carries (`?v=<code>`), so one document's QR cannot be
  used to guess another's. (The query name is `v`, not `c`: Apps Script reserves `c` and `sid`, and an `/exec` URL
  carrying `?c=…` returns Google's own 400 "Page not found" before the script runs.)
- `status` is `APPROVED`, and becomes `WITHDRAWN` or `CHANGED` if that happens later.

Keep this sheet **private** (do not share it). The web app reads it on your behalf; the public never sees the sheet.

## One-time setup

1. In Google Drive, note the **Verification Log** spreadsheet's id (the long id in its URL between `/d/` and `/edit`).
   Give that id to your installer so they can put it in Smart Layer's config (`[approvals].verification_sheet_id`).
2. Go to <https://script.google.com> → **New project**.
3. Delete the sample code, paste the contents of `Code.gs` from this folder, and save.
4. **Project Settings → Script properties → Add script property**: name `SHEET_ID`, value = the spreadsheet id from
   step 1. (Alternatively paste the id into the `SHEET_ID` line at the top of `Code.gs`.)
5. **Deploy → New deployment → type: Web app.**
   - Description: `Smart Layer verify`
   - **Execute as:** Me
   - **Who has access:** Anyone
   - Click **Deploy**, grant the one-time permission it asks for.
6. Copy the **Web app URL** (ends in `/exec`). Give it to your installer to put in Smart Layer's config
   (`[approvals].verify_base_url`). Smart Layer will then print QR codes that open `…/exec?v=<code>`.

That is all. Test it by opening `<web-app-url>?v=<code>` with any code from the sheet — you should see the confirmation.
An unknown code shows **NOT FOUND**.

## Notes

- "Execute as: Me" means the page reads the sheet with your Google account, so the sheet can stay private.
- If you ever move or recreate the Verification Log sheet, update the `SHEET_ID` script property (and the id in
  Smart Layer's config) — no code change is needed.
- To stop the public page, delete the deployment in Apps Script; Smart Layer keeps working and simply stops printing
  the verify URL once `verify_base_url` is cleared in its config.
