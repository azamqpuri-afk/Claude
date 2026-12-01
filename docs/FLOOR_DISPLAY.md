# Factory-floor display (kiosk) — item AU

An always-on shed monitor that shows looms, production, beams, store stock and gate
counts in large type on a dark screen. It is **view-only** and deliberately carries
**no money and no customer/supplier names**, so it is safe for anyone on the floor to
see.

Open it at:

```
http://<mill-pc>:<port>/floor
```

## 1. Turn it on

In `config.toml`, give the floor screen a login. Two ways — pick one:

**A device token (simplest for a dedicated kiosk PC):**

```toml
[floor]
token = "a-long-random-string-only-you-know"
refresh_seconds = 60
```

The kiosk opens `http://<mill-pc>:<port>/floor?floor_token=a-long-random-string-only-you-know`
**once**. The token is then remembered on that PC (a long-lived cookie) and dropped from
the address bar, so after that the page just needs `/floor`.

**Or a dashboard login** (if you already use the `[serve] password`):

```toml
[dashboard]
floor_users = ["floor", "shed"]   # these user names, with the dashboard password, see only the floor
```

Either way, a floor login can reach **only** `/floor` and `/api/floor`. Every other page
and every API returns **403** — the floor screen can never see finance, the Edits tab, or
anyone's name, and can never change anything.

Turn individual sections off if you don't want them:

```toml
[floor.sections]
gate = false
folding = false
```

## 2. Auto-start Chrome in kiosk mode at Windows login

1. Create a shortcut (right-click the desktop → New → Shortcut) with this target — put it
   on **one line**, and use your mill PC's own port and token:

   ```
   "C:\Program Files\Google\Chrome\Application\chrome.exe" --kiosk --noerrdialogs --disable-session-crashed-bubble --incognito "http://localhost:8080/floor?floor_token=a-long-random-string-only-you-know"
   ```

   - `--kiosk` fills the whole screen with no toolbars.
   - `--noerrdialogs` / `--disable-session-crashed-bubble` stop Chrome nagging after a power cut.
   - drop `--incognito` if you want the remembered-token cookie to survive a reboot (then the
     URL can be just `/floor` from the second launch on).

2. Name the shortcut **Floor Display**.

3. Make it start at login: press `Win + R`, type `shell:startup`, Enter, and drop the
   shortcut into that **Startup** folder. It now opens by itself whenever Windows logs in.

4. (Optional) In Windows Power settings, set the monitor to never sleep on that PC.

## 3. Survives restarts and power cuts

The page refreshes itself every `refresh_seconds` and, if the mill server is down (a reboot,
a power cut, the Task Scheduler not up yet), it shows a **"Reconnecting…"** overlay and keeps
retrying — it never goes blank — then fills back in on its own when the server returns.

## 4. Theme

The floor screen is **dark by default** (easy on the eyes on a wall monitor). Add
`?theme=light` to the URL to force light, or leave it to follow the mill's Look & feel / Auto
setting.
