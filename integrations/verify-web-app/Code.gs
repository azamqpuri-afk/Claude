/**
 * Smart Layer — public document-verification page (Google Apps Script web app).
 *
 * The QR on a signed document points here as  <web-app-url>?v=<code>.  The param is 'v', NOT 'c': Google Apps
 * Script web apps reserve the query names 'c' and 'sid', and an /exec URL carrying ?c=... returns Google's own
 * HTTP 400 "Page not found" before doGet() ever runs.  This page reads the mill's private
 * "Verification Log" Google Sheet (written by Smart Layer on each approval) and shows ONLY a minimal confirmation:
 * a green "Document Verified" (or red WITHDRAWN / amber CHANGED / red NOT FOUND) and the document's type, number,
 * date, who approved it and when. It shows NO figures, NO Drive links, NO hashes and NO ERP data, and it never
 * touches the mill PC or the Smart Layer server. All output is HTML-escaped.
 *
 * The sheet's first tab has the header row: code | type | printed_no | date | approved_by | approved_at | status
 *
 * Deploy: see README.md. Set the spreadsheet id either in SHEET_ID below or as a Script Property named SHEET_ID.
 */

var SHEET_ID = '';   // paste the Verification Log spreadsheet id here, or set a Script Property named SHEET_ID

function doGet(e) {
  // read 'v' (the public code). 'c' and 'sid' are reserved by Apps Script and never reach here, so they are not read.
  var code = (e && e.parameter && e.parameter.v) ? String(e.parameter.v) : '';
  var row = code ? lookup_(code) : null;
  return HtmlService.createHtmlOutput(page_(row))
    .setTitle('Document Verification')
    .addMetaTag('viewport', 'width=device-width, initial-scale=1');
}

function sheetId_() {
  var p = PropertiesService.getScriptProperties().getProperty('SHEET_ID');
  return (p && p.trim()) ? p.trim() : SHEET_ID;
}

function lookup_(code) {
  try {
    var sh = SpreadsheetApp.openById(sheetId_()).getSheets()[0];
    var data = sh.getDataRange().getValues();
    for (var i = 1; i < data.length; i++) {            // row 0 is the header
      if (String(data[i][0]) === String(code)) {
        return { type: data[i][1], no: data[i][2], date: data[i][3],
                 by: data[i][4], at: data[i][5], status: data[i][6] };
      }
    }
  } catch (err) { /* fall through to NOT FOUND */ }
  return null;
}

function esc_(s) {
  return String(s == null ? '' : s)
    .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
}

function page_(r) {
  var css = '<style>body{font-family:system-ui,Segoe UI,Arial,sans-serif;margin:0;background:#f5f6f8;color:#1a1a1a}'
    + '.card{max-width:420px;margin:8vh auto;background:#fff;border-radius:16px;padding:26px 22px;'
    + 'box-shadow:0 2px 16px rgba(0,0,0,.08)}.big{font-size:22px;font-weight:700;margin:0 0 14px}'
    + '.ok{color:#1a7f37}.warn{color:#b54708}.bad{color:#b42318}'
    + '.row{display:flex;justify-content:space-between;gap:12px;padding:7px 0;border-top:1px solid #eee;font-size:15px}'
    + '.row b{color:#556;font-weight:600}</style>';
  if (!r) {
    return css + '<div class="card"><p class="big bad">NOT FOUND</p>'
      + '<p>This is not a Smart Layer signed document.</p></div>';
  }
  var st = String(r.status || 'APPROVED').toUpperCase(), head, cls;
  if (st === 'WITHDRAWN') { head = 'WITHDRAWN'; cls = 'bad'; }
  else if (st === 'CHANGED') { head = 'CHANGED after signing'; cls = 'warn'; }
  else { head = '\u2713 Document Verified'; cls = 'ok'; }
  var fields = [['Document', r.type], ['No.', r.no], ['Date', r.date], ['Approved by', r.by], ['Approved at', r.at]];
  var body = fields.filter(function (x) { return x[1] !== '' && x[1] != null; })
    .map(function (x) { return '<div class="row"><b>' + esc_(x[0]) + '</b><span>' + esc_(x[1]) + '</span></div>'; })
    .join('');
  return css + '<div class="card"><p class="big ' + cls + '">' + esc_(head) + '</p>' + body + '</div>';
}
