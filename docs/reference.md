# Polar reference

Note: card text is Spanish today. Names such as `prod-op`, `release-desk`, `agent-bus`, `herdr` and `polar-notify` are example integrations from the author's private harness; they are optional.

Reference notes for Polar (older, detailed internals; see the main README for an overview). Claude sessions queue a request.
Polar sends the owner a DM with buttons. The owner's click is the approval.
Polar, not Claude, posts the reply, with the owner's user token.

Only `POLAR_OWNER_ID`  can act on the buttons.

## Parts

- `polar/db.py`: SQLite queue (`requests` table). Status: pending, shown, sent, chosen, discarded, expired, failed, answered, skipped (old rows only), revise, replaced, noted (a posted report: no click needed, not an open card), filed (a report folded to one line after 24 h). The `meta` table holds small state: the catch-up marks, the «Pendientes» message, the group Go message and the thread fallbacks.
  `sending` is an internal status that stops a double post.
- `polar/cli.py`: the `polar` command. It writes SQLite only. It never calls Slack.
- `polar/core.py`: app logic. It takes Slack clients as arguments, so tests use fakes.
- `polar/app.py`: Socket Mode wiring, `polar serve`, `polar doctor`.
- `polar/gmail.py`: Gmail (OAuth, search, thread, draft, send). Used by the `email` card and `polar mail`.
- `polar/tasks.py`: tasks from the owner's DMs: parsing, the pick card, the tmux launcher, steering.
- `polar/blocks.py`: Block Kit messages and the edit modal (Spanish text).
- `slack/manifest.yaml`: the Slack app manifest.
- `deploy/`: LaunchAgent plist and `install.sh`.

## Commands

```sh
bin/polar ask reply --channel C… [--thread TS] (--text T | --text-file F) --title T --context T --requester R
bin/polar ask decision --title T --context T --option go:Go --option wait:Esperar --requester R
bin/polar ask decision ... --canary   # test card for a health check: no DM
bin/polar ask … --replaces <id>   # the new card replaces your earlier card <id>
bin/polar ask decision|questions … --new   # send it although a similar card exists
bin/polar discard <id>            # withdraw your own card (shown, pending or revise)
bin/polar status <id>
bin/polar list [--status pending|open|all] [--since ISO]
bin/polar expire
bin/polar doctor
bin/polar serve
```

### Duplicate check

`polar ask decision` and `polar ask questions` from a session first look for a card of any session with almost the
same title: pending or shown, or chosen, answered or sent back («Pedir cambios») in the last 48 hours. Two titles match
when they are identical word for word (case, accents and punctuation do not count), or when they have the same set of
at least 3 significant words and the same numbers in the same order. Only articles and fillers are not significant;
words such as desde, hasta, con, sin, para, por, no or ya count. A leading «X:» of at most 3 words is dropped when both
titles have it, or when only one has it and it is the owner's first name (`POLAR_OWNER_FIRST_NAME`; not set: it is
kept); two different prefixes never match. Links are not compared. The numbers and lists are constants in
`polar/db.py`. On a match the command exits 2, creates nothing and prints up to 3 cards with the owner's answer. Then:
use that answer (or wait for it) and send no card, or run the same command with `--new` for a different question. When
the card is your own and still open, `--replaces <id>` also works. A broken card is left out of the comparison; when
the check itself fails, one warning goes to stderr and the card is created. Not checked: reply, email, report and agent
cards, canary cards, «Te espera:» and «Una sesión pasó US$…» cards, and system requesters (names with no session id,
such as a watchdog).

`--replaces <id>` works on a card in pending, shown, revise or noted. For any other status, or an unknown id, the
command exits 2, prints the status, the owner's answer and the next step, and creates nothing.

### Report evidence and the corrections digest

A report from a session (requester starts with a session id, also after `prod-op <op>`) must have a «what I
checked» section: a heading or bold line with revisé / comprobé / verificación / pruebas / checked, with at least 12
characters under it. Polar refuses it otherwise (exit 1, the reason in `error`). Scripts, the release desk and
`--silent` notices are exempt. Off switch: `POLAR_REPORT_EVIDENCE=off`.
A report of an owner-task session (the caller's `POLAR_SESSION_ID` matches a task) must also start with the answer:
line 1 is `Resultado: <one sentence>` (at least 10 characters), or a «Resultado» / «Respuesta» heading with the
sentence under it. Polar refuses it otherwise. Off switch: `POLAR_REPORT_ANSWER=off`. A follow-up task from a card
also carries the owner's original request.

Both `revise-digest` and `product-edition` put a block of weekly figures before the corrections (`polar/weekly_figures.py`):
the last full week (Monday to Monday, local time in `POLAR_TZ`, default UTC) next to the week before. It counts cards (canary cards
apart), real corrections (`instructions` and a `via` that is not a one-tap button) with rates, one-tap follow-ups,
«Responder» notes, hidden cards, owner texts with no task, time to decide, delivery to the session (agent-bus DB),
and from `data/polar.log` dead clicks, restarts, failed web taps (`web action failed:` lines and `web tap failed:` lines except a 409 repeat tap on a card already decided or replaced, which is counted apart)
and closed connections. A missing source prints «sin dato». It is read only.
`polar revise-digest [--days 7]` prints the owner's real corrections («Pedir cambios»; a `--next` tap is not one).
`--start` saves the full list in `data/revise-digest/<date>.md` and starts one owner task through the web API
(`POLAR_WEB_PORT`): the session groups them and proposes 1–3 rules in one decision card. It starts nothing with fewer
than 2 corrections. Run it from your own scheduler, for example one weekly job.

`polar product-edition [--start]` prints (or, with `--start`, starts as one owner task) a weekly numbered edition.
The task reads the last edition in `data/product-edition/`, the week's sources and the owner's corrections; with 2+
corrections it also proposes rules. Settings: `POLAR_EDITION_NAME` (title, default «Producto») and
`POLAR_EDITION_SOURCES` (where the session reads). Run it from your own weekly job instead of `revise-digest`, so
Monday brings one card, not two.

### Next step and silent reports

The report of an owner task stays visible even when it asks nothing, because it is the owner's answer
(`POLAR_OWNER_ANSWER=every`, default; `first` keeps only the first one visible). Cards made by the headless router
run (`ROUTER_TICK=1`) name no session (`slack-router`), so «Pedir cambios» on them starts a new task.

Reminders for open cards skip the owner while he is inside the web UI (mtime of `POLAR_PRESENCE_FILE`, default
`owner-active` in the data dir, within `POLAR_PRESENCE_SECONDS`, default 150) and send at most one merged DM per
`POLAR_REMINDER_EVERY_MIN` minutes (default 60).

A report card has a «⏭️ Siguiente paso» button. One tap is the same as «Pedir cambios» with a fixed text that asks
the session to do the next step it proposed. A report with no `--next`, `--revisar`, `--resume` and no `--file`
asks the owner for nothing, so Polar stores it as a `--silent` report (no card, no DM). `--card` keeps it as a card.

### Pedir cambios

Reply, decision, questions and report cards have a «🔁 Pedir cambios» button. The owner types what to change.
The card becomes «🔁 Pediste cambios: …» with status `revise`, and `polar status <id>` shows
`instructions`. The session then writes a new card with `polar ask … --replaces <id>`. Polar closes
the old card as «↪️ Reemplazada por una tarjeta nueva» (status `replaced`) and the new card shows
«Reemplaza una tarjeta anterior». `polar discard <id>` withdraws a card in status shown, pending or revise.
On a questions card, the answers and the note already given go at the end of `instructions`
(`Respuestas ya dadas: 1 = …; 3 = …. Nota: …`).

`polar report … --next "TEXT"` (repeat, max 3, 1 to 70 characters) adds a follow-up. With one
follow-up the card has a «➡️ TEXT» button; one tap moves the report to `revise` with `instructions` = TEXT and
`via` = `next`; the card shows «➡️ Seguimiento: TEXT». With 2 or 3 follow-ups the card has checkboxes and a
«▶️ Empezar marcados» button (nothing marked: «Marca al menos un seguimiento.», no change). The result keeps `via` =
`next` and adds `indexes` (ascending) and `steps` (the texts); `instructions` is the one text, or one line
«1) A 2) B» for several; the card shows «➡️ Seguimientos: A · B». `--link` (max 5), `--file` and `--resume` are the other report options.
`polar report … --silent` stores a notice that needs no action: status `noted`, `dm_done=1`, no `dm_ts`, so Polar
sends no DM. the owner's web page and the web page show it like any posted report. `--silent` refuses `--file` (no thread to attach to).
A follow-up tap (`--next`) or «Reanudar» on a silent report works from the web page only; it starts a new task thread
when the session behind the report does not read the answer.

## Web API

A local HTTP API lets a web page on the same server record the owner's decisions. Each action calls the
same `Polar.on_*` method as the Slack button, as the owner, so status checks, the DM refresh, the result for
the requester session and the Slack or Gmail post are the same. The stored result gets one extra key,
`"src":"web"`, and the DM line ends with «· desde la web».

- `polar/webapi.py` starts from `polar serve` in a daemon thread. It binds `127.0.0.1` only.
  `POLAR_WEB_PORT` sets the port (default 8791; `0` turns it off). A busy port only logs one line.
  `POLAR_WEB_ALLOW` (a comma list of `send` and `prod`) turns on the two gated actions: `send` (a message to
  another person) and the Go of a prod-op step. Default: none; the API answers 403 «… se hace desde Slack».
  `GET /health` lists what is on in `allow`.
- Auth: `Authorization: Bearer <token>`. The token is in `data/web-token` (mode 0600, made on first start).
  Wrong or missing token: 401. A `Host` other than `127.0.0.1:<port>` or `localhost:<port>`: 403. Body over 64 KB: 413.
  A reverse proxy must send one of those Host values.
- `GET /health` gives `{"ok":true}`.
- `POST /act` takes JSON `{"id": "<card id>", "action": ...}`:

| action | extra fields | card | core method |
| --- | --- | --- | --- |
| `choose` | `option` | decision, report (`ok`, `resume`) | `on_choose` |
| `answer` | `answers` {question key: option key or free text}, `note` | questions | `on_q_answer` / `on_q_submit`, then `on_q_send` |
| `send` | optional `text` (edited text) | reply, email | `on_edit_submit` (with text), then `on_send` |
| `discard` | | reply, email | `on_discard` |
| `revise` | `text` | reply, decision, email, report, questions | `on_revise_submit` |
| `next` | `index` (int) or `indexes` (list of 1 to 3 distinct ints) | report | `on_next` |
| `later` | `when`: `manana`, `3d`, `lunes` or `prod` | report; decision or questions already answered | `followups.add_later` (bus `followup add --by owner`); 200 `{ok, followup}`; 400 bad input, 409 not allowed on this card, 422 the bus refused (Spanish `error`). The status does not change |
| `fu_cancel` | `fu` (int, bus follow-up id) | any card that lists it | `followups.cancel_followup` (bus `followup cancel`); 200 `{ok, followup}` (`state` `delivered` means too late) |
| `seen` | | any | none (a report is «noted» from the start); returns the status |

`answer` needs an answer for every question (earlier answers from Slack count). `POLAR_WEB_URL` adds a
«📄 Informe completo» link button on report cards: `<POLAR_WEB_URL>/informes/<id>`.

Answer: 200 `{"ok":true,"status":"<status after>"}`. Refused: 400 (bad input) or 409 (wrong kind, wrong status,
unknown id) with `{"ok":false,"error":"<texto>"}`; 409 also has `status`. A repeat on a decided card gives 409
and changes nothing. If the post to Slack or Gmail fails: 502 with `"status":"failed"` (the card shows «Falló»).

## Web UI

`polar/web/` is a server-rendered web UI (standard library HTTP server, Markdown for card bodies). `polar serve`
starts it in a daemon thread when `POLAR_UI_PORT` is set; unset or `0` keeps it off, and a busy port only logs one
line. It binds `127.0.0.1`. The log line gives the URL, the command that prints the login link and
`POLAR_WEB_URL`; it never holds the token.

Login: `polar ui-url` prints `http://127.0.0.1:<POLAR_UI_PORT>/login?token=<token>` (exit 2 when `POLAR_UI_PORT` is
not set). Open it once: it sets the cookie `polar_ui_<port>` (`HttpOnly; SameSite=Lax; Path=/; Max-Age` 180 days).
The link is a permanent credential until the secret is rotated: delete `data/web-token` to log out every browser.
The token is `HMAC-SHA256(secret, "polar-ui-login")`, the cookie value `HMAC-SHA256(secret, "polar-ui-session")` and
the CSRF token an HMAC of the secret and the cookie value; the secret is the web API token in `data/web-token`. Without
the cookie, every route except `/login`, `/healthz` and `/static/` answers 401 (a short HTML page for pages and
files, JSON for `/api/` and POST). The login keeps out other OS users, web pages and scripts that only find the port;
a program that runs as your own OS user can read the secret and the database, so it can act as you.

| Variable | Default | Meaning |
| --- | --- | --- |
| `POLAR_UI_PORT` | none | Port of the UI. Unset or `0`: off. |
| `POLAR_UI_HOSTS` | none | Comma list of extra `Host` values (a reverse proxy host name). Origins `http://` and `https://` of each are allowed. |
| `POLAR_UI_OWNER` | none | When set, the owner header must equal it, else 403. |
| `POLAR_UI_OWNER_HEADER` | `Tailscale-User-Login` | Header that carries the owner login. |
| `POLAR_UI_LANG` | `en` | `en` or `es`. All UI strings are in `polar/web/strings.py`. |
| `POLAR_TZ` | system zone | Time zone of the dates on the pages. |
| `POLAR_WEB_URL` | none | The URL you open the UI at. Reminders and report cards link to `<POLAR_WEB_URL>/?c=<id>` and `/informes/<id>`. |
| `POLAR_WEB_ALLOW` | none | `send` shows and allows Send on reply and email cards. |

Routes:

| Route | What |
| --- | --- |
| `GET /login?token=` | Right token: sets the session cookie, 303 to `/`. Else 403. |
| `GET /` | Pending: open action cards (oldest first), then reports not seen. `?c=<id>` puts that card first; a closed card shows read-only. |
| `GET /history` | Decided cards by day, newest first, `?page=N`. Reports that were filed, replaced or expired are left out. |
| `GET /reports`, `/informes` | All reports, newest first, `?q=` searches title, context and text, `?page=N`. |
| `GET /reports/<id>`, `/informes/<id>` | One full report. |
| `GET /files/<id>/<n>` | File `n` of the card, only inside `data/files` or `data/uploads`. |
| `GET /api/state` | `{"v": <version stamp>, "waiting": n}`. The page polls it every 5 s. |
| `GET /healthz` | `{"ok": true}`. |
| `POST /api/act` | `{"id", "action", ...}` with `X-CSRF-Token`. Runs `webapi.perform` in process. `seen` maps to `choose` `ok` on a report. |

`polar demo [--port 8792] [--lang en|es]` starts only the UI on a fresh temporary data dir with invented cards. It
ignores `POLAR_DATA_DIR`, makes its own secret in that folder, prints its login link at start, and uses the real core with a fake Slack client, so actions change only
the temporary database. The folder is removed on exit.

## Tasks (send an agent from Polar)

The owner writes to Polar in the DM. Polar needs the `message.im` event, the `im:history` bot scope
and the app Home «Messages» tab (all in `slack/manifest.yaml`). Without the event, nothing breaks:
Polar only does not see DMs.

- A message with files (images, PDFs, sheets) is read too. Slack sends it with subtype `file_share`. Polar
  downloads each file into `data/files/<message ts>/` (bot scope `files:read`; the user token, also with
  `files:read`, is the fallback for files of forwarded messages and of channels where Polar is not a member).
  The task or steer text ends with «Archivos adjuntos del mensaje (N): …» and the command
  `polar files <message ts>`, which prints the local paths (the laptop wrapper copies the files to
  `~/.local/state/polar/files/` first). The notice says «🧭 Recibido (📎 2 archivos).». A message with only
  a file is a task («Revisa los archivos adjuntos.»). A voice note or video (`audio/*`, `video/*`) is
  transcribed first: the Slack caption, else local `ffmpeg` + `whisper-cli` (model `POLAR_WHISPER_MODEL`, default
  `~/.local/share/whisper/ggml-large-v3-turbo-q5_0.bin`, 300 s limit) in a thread, so the Slack ack is not held. The
  text goes into the task as «Transcripción de …». `claude -p --model haiku` splits it into topics: one topic is
  one task; 2 or more topics are a pick list (2 are enough here; typed lists need 3), each item with its topic text
  and a pointer to `polar files <ts>`. No binary, no model or any failure: a plain file task. A message with files never becomes a pick list. HEIC
  photos become JPEG. Folders older than 30 days are deleted. `polar thread` lists the `files` of each
  message; `polar files <file id>` downloads one.
- `polar replay <message ts>` reads one DM of the owner again: for a message that came while Polar was down
  or that an old version dropped. A message that Polar already took changes nothing.
- A top-level message is a new task (kind `task`, title = first line clipped to 60). Polar answers
  «🧭 Recibido. Abro una sesión…» in the thread of the message. The thread is the task thread.
- A message of 3 or more lines (bullets, numbers or plain lines) makes one pick (status `planning`) instead.
  Polar answers «🧭 Recibí N tareas. Las ordeno…». The laptop router writes a plan (`polar picks --json`,
  then `polar plan-set <id> --file plan.json`). Polar turns the reply into a planned card: groups
  «▶️ Recomiendo empezar», «🔄 Ya en marcha», «🕒 Después», «✅ Ya hecho», «🗑️ Descartar», checkboxes (10 for each
  block), «Arrancar las marcadas» and «Ver lista original». Each checked item becomes a task with its own
  thread. An item with a `session` goes straight to `routed` (high confidence), without triage.
  No plan in `POLAR_PLAN_TIMEOUT` (600 s): the reply becomes the plain card with «No llegó el plan; aquí está la
  lista tal cual.». `plan-set` also accepts a pick in status `open`: Polar posts the plan as a new card in the
  thread and marks the old card «Reemplazada por el plan de abajo.».
  Plan JSON: `{"summary", "groups": [{"key": now|running|later|done|drop, "items": [{"i", "title", "reason",
  "session", "label", "checked"}]}]}`. Each item index appears once.
- A thread reply under a task is steering. A reply under a card whose requester is a server task also
  goes to that task. A reply under any other card goes to the requester (`polar steers`).
- A card whose requester names no session (empty, a script name such as `watchdog`, `unknown-session`) has no
  reader. When the owner writes on it («Pedir cambios» or a thread reply), the text starts a task in the card's
  thread: triage finds the session that owns the subject or opens a new one. On an «Abrir agente» card the text
  starts the agent with the brief and the owner's instruction (no triage). `tasks.has_session` holds the rule;
  it is the same rule as in `polar-notify` (a session id, or the release desk, which reads its own cards).
  A script in `tasks.SELF_READERS` (`memory-notice`) reads its own cards with `polar status`: the owner's text
  starts no task.
- `→ 3 text` or `-> 3 text` steers laptop Herdr tab 3. The laptop relay delivers it (`polar steer-done <id>`).
- Triage: a new task first has status `triage` (Polar does not launch it). The laptop router answers with
  `polar triage-set`. `--none` or low confidence: `queued` (new session). High or medium: status `routed` at once, with no question to the owner. The thread
  says «➡️ Lo mandé a <label>: <reason>» (medium: «… (coincidencia probable): <reason>») with the button
  «No, sesión nueva». Old rows in status `confirm` still work: a card «¿Es de <label>?»; no click in
  `POLAR_CONFIRM_TIMEOUT` (600 s) means a new session. No answer in `POLAR_TRIAGE_TIMEOUT` (300 s) means a new session and the thread says
  «Sin respuesta de la laptop; abro sesión nueva.». `POLAR_TRIAGE=0` turns triage off. Each pick item has its
  own task, thread and triage. The laptop delivers routed tasks (`polar routes`, then `polar route-done <id>`).
  After delivery the «No, sesión nueva» button does nothing.
- Area (the folder of a new session): `polar triage-set … --area work|personal`. With no `--area`: `work` for
  `--none`, the area of the matched session for `--match`. `work` runs in `~/work` (`POLAR_WORK_DIR`), where a shared
  team memory may read each prompt. `personal` runs in `~/personal` (`POLAR_PERSONAL_DIR`): work that is not team
  work. That folder is in no git repo and not under `~/work`, so that memory reads nothing there. A match keeps its
  area too (a later «Sesión nueva» opens in that folder). A task that the thread owner or a plan sends to a session
  takes the area of that session. `polar resume` and a handoff from a server session use the area of the Polar task
  that started the session (`work` when Polar did not start it). Every task that no triage answer reaches starts in
  `work`: the triage timeout, `POLAR_TRIAGE=0`, an «Abrir agente» card, a card with no session when triage is off.
  A failed route keeps the area of the match. A resumed session keeps its saved model: Polar asks `agent-bus resume-flag <session>` and passes that `--model` (no flag when the bus cannot answer). A new task asks `agent-bus start-flag --session <id> --text=<text>` for its model: the bus holds the rule (`AGENT_TASK_MODEL`, Fable for hard tasks, opus at the weekly Fable limit) and records the choice; with no answer from the bus the task starts on `--model opus`. Both calls pass `--with-effort`, and the answer is `--model M --effort E` (each part optional): the level asked with `task-open --effort` or the default of the tier (build = high, routine = medium) for a new task, and the level the session last ran at for a resume. When the answer has no effort (an older bus, or no answer), Polar adds the level itself: for a new task the asked one or the tier default, for a resume only the asked one. To add an area, add one row to `tasks.AREAS` and one choice to the CLI.
- Status follows the bus: `follow_bus` (tick step, at most once each 60 s, one `agent-bus sessions --json --days 30`
  call) follows each session to its newest handoff or wake successor. Bus `closed` sets `done`; a `running` task
  whose session is `parked` sets `parked`; a `parked` task whose successor is live on the server in a `task-*` tmux
  sets `running` (with the new tmux and session id). A routed task (delivered) whose target closed sets `done` with no
  Slack change. A laptop task is `done` only when the bus ended it more than 10 min ago. Slack gets an in-place edit
  of the status message only (never a new post), at most 10 edits in one run. A bus failure changes nothing; `reap`
  asks the bus before it decides `parked` or `done`. `polar follow-bus [--dry-run]` runs one pass by hand.
- Placement: a task with a machine named (`--where`) goes there. With none, Polar chooses once, when the task enters
  the queue (after triage, not before). It takes the first of these:
  1. The server, when the text names something that only the server has: `prod-op`, `~/polar` (not the command
     `~/polar/bin/polar`), `~/release-desk`, the release desk to run or look at, or a word of `POLAR_PLACE_TIED`.
  2. The server too, when the work is about what lives there (a mention of Polar, agent-bus, the web app name
     `POLAR_APP_NAME`, `POLAR_SERVER_NAME` or a word of `POLAR_PLACE_PREFERS`), but then a full server may pass it to
     the laptop. Where a task came from («pon la respuesta en Polar») does not count.
  3. `POLAR_DEFAULT_WHERE` (`server` or `laptop`), when you set it.
  4. The laptop when `agent-bus laptop-room --json` says that it has room, else the server. An error, a bad answer or
     3 s with no answer is «no room»; one tick of the daemon looks once. The router must leave `--where` out to get
     this choice. Several tasks in one minute: the automatic tasks that wait for the laptop and the tasks that it claimed
     after the measure count against its free places (`polar_limit` less `polar_tasks` of the room); the rest go to the
     server. A named laptop task and a handoff do not follow the room rules.
- `POLAR_PLACE_TIED` and `POLAR_PLACE_PREFERS` are one regular expression each (`word-a|word-b`), read with no case.
- The row keeps the choice: `place_by` (`given`, `default`, `auto`, `tied`, `overflow` = the laptop took it because the
  server was full, `grace` = the laptop did not take it or gave it back), `place_why` (short Spanish for the owner),
  `placed_at` and `auto_placed` (1 when Polar chose; it stays 1 when the task moves). `asked_by` keeps the requester
  while the laptop holds the task.
- A laptop task waits `POLAR_LAPTOP_GRACE` seconds (120; at most 60 for an automatic one, from the choice) for the
  laptop to claim it. Then the server may start it too, and the laptop may still claim it until one of them does. The
  laptop lists the queue with `polar queue --json` (id, text, title, thread_ts, created_at, where_hint, overflow,
  auto_placed, place_by, place_why, requester, area, cwd) and takes one with
  `polar claim <id> --host laptop --tab <label> --session <sid> [--pane <pane>]`. The claim is atomic (queued to
  running, column `host` = `laptop`); it exits 1 when the task is not queued any more (the server took it) or when only
  the server may run it. `polar unclaim <id> --session <sid> --why <text>` gives it back when the laptop could not open
  it: only for the session of the claim and while it runs. It goes to the server with no grace (a handoff waits for the
  laptop again) and gets its first requester back. Polar does the same by itself (`take_back`, at most once a minute)
  for a claim older than 10 min whose session the bus never saw, when the laptop has sent no beat for 10 min. Two looks
  at least 5 min apart must say so, with none between them that says otherwise (a restart of the daemon starts the count
  again): after an outage of the server the registration of a session that works may still be on its way. With the
  laptop there, or on a bus error, it does nothing. The server tick then posts «▶️ Abrí "<title>" en la laptop
  (pestaña <n>).».
  `polar task-done <id>` (the laptop tab closed) sets `done` and edits the task's status message to «✅ Terminó». Polar does not reap, launch
  or tmux-steer a `host=laptop` task. A thread reply (or a card reply) for it appears in `polar steers` with
  requester `<session> <pane>`, and the laptop types it into the pane.
- After the grace, the server launcher runs in the server tick (every 5 s). For each queued task it starts
  `tmux new-session -d -s task-<id> -c <area folder> "claude --session-id <uuid> \"$(cat brief)\""`
  when fewer than `POLAR_TASK_MAX` (code default 4, service file 14) `task-*` tmux sessions hold a slot and free memory
  (vm_stat free + inactive + speculative) is at least `POLAR_TASK_MIN_FREE_GB` (2.5). Else it posts
  «⏳ En cola: n antes» and marks the task `overflow`: the laptop may then claim it even when `where_hint` is
  `server` (overflow to the laptop when the server is full), but not a task with `--where server` or one that needs
  the server. A finished tmux session becomes `done` (the status message turns to «✅ Terminó: <report>», or «sin informe todavía» until a report comes); a session that parked
  (marker file in `~/.local/state/agent-bus/parked/`) becomes `parked`.
- Polar pre-accepts the Claude Code folder trust for the area folder (`~/work` or `~/personal`) in `~/.claude.json`. It does so only for a folder inside `POLAR_TRUST_ROOTS` (comma list of folder names in `~`, default `work,personal`), never inside `POLAR_TRUST_DENY` (default `oss`), `~` or `/`; the keys are the folder, its Git root and the main checkout root. It never uses
  `--dangerously-skip-permissions`: the session asks for permissions in its tmux pane. Attach from the laptop.
- A card with `--requester "<session id> task-<id>"` gets its outcome typed into the session by Polar.
- Env: `POLAR_LAPTOP_GRACE`, `POLAR_TASK_MAX`, `POLAR_TASK_MIN_FREE_GB`, `POLAR_WORK_DIR`, `POLAR_PERSONAL_DIR`, `POLAR_CLAUDE_BIN`, `POLAR_CLAUDE_ARGS`, `POLAR_TMUX_BIN`.

```sh
bin/polar tasks [--json] [--status running]   # id, title, status, tmux, session_id, thread_ts, created_at, activity_at, place_by, place_why
bin/polar queue --json                        # queued tasks for the laptop (fields above)
bin/polar claim <id> --host laptop --tab <label> --session <sid> [--pane <p>]  # exit 1 when not queued
bin/polar unclaim <id> --session <sid> --why "…"  # the laptop gives it back; exit 1 when that session does not hold it
bin/polar task-done <id>                      # the laptop tab closed
bin/polar task-open --title T --text-file F [--where server|laptop] [--tier routine|build] [--area work|personal]
                    [--effort low|medium|high|xhigh|max]
                                              # the leader session opens a task (see below)
bin/polar steers                              # undelivered laptop steering (JSON list)
bin/polar triage --json                       # tasks that wait for a match (id, text, thread_ts)
bin/polar triage-set <id> --match <session_id> --label "tab 3 · title" --confidence high|medium --reason "…"
bin/polar triage-set <id> --none              # no session fits: new session
bin/polar routes                              # routed tasks not yet delivered (JSON list)
bin/polar route-done <id>                     # the laptop delivered a routed task
bin/polar route-failed <id>                   # the laptop could not deliver; opens a new session
bin/polar steer-done <id>                     # the laptop delivered it; Polar posts «↪️ Enviado …»
```

Sessions call it with `ssh <server> <polar>/bin/polar …`.
`ask` prints `{"id": "…"}`. Reply text has a limit of 2600 characters.

### Tasks that the leader session opens

`polar task-open` creates a normal owner task, queued with no triage and no notice when it is created.

- Only the session that holds the bus lane `leader` (`agent-bus lane who`) may call it. Polar reads the caller's
  session id itself (the session file of its process first, then `POLAR_SESSION_ID`, as agent-bus does) and refuses a
  `--requester` of another session. With no answer from the bus it refuses (exit 2). The check stops a session that
  calls it by mistake. It is no lock: the leader's own subagents pass it, and so does a process that sets
  `POLAR_SESSION_ID` or `AGENT_BUS_BIN` by hand.
- Limit (exit 2): 8 such tasks queued or running for each machine. A queued task counts where it goes, a running one
  where it runs (a parked task that runs again is not counted, nor one whose result the bus has, `delivered_at`,
  though its session is open). It is a constant in `polar/tasks.py`, not an environment value. A laptop task that the laptop did not take starts on the server only when the server has a free
  place of its 8.
- `--effort` is the reasoning effort of the session. Not given: build = high, routine = medium, no tier = the setting
  of the machine (no flag).
- With `--where laptop` the laptop claims first, the server after the grace. With no `--where` Polar chooses (see
  Placement above); with no machine free it refuses (exit 2). It prints `id`, `where`, `status`, `place_by` and
  `place_why`.
- The task row has `msg_ts` `leader:<12 hex>`. The first line of the task tells its session how to send the result to
  the leader. When the start fails on the server, Polar tells the leader (not when the laptop claims the task and fails
  to start it).

## Tokens

Polar reads `polar-bot-token`, `polar-app-token` and `polar-user-token` from the macOS keychain
(account = `$USER`). Env vars `POLAR_BOT_TOKEN`, `POLAR_APP_TOKEN` and `POLAR_USER_TOKEN` are the
fallback for tests. Polar never prints or logs a token.

## Test

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/python3 -m pytest
```

Tests use no network.

## Token files (no keychain)

If the keychain has no token, Polar reads `~/.config/polar/{bot,app,user}-token`. The folder must be mode 0700 and each file 0600, or Polar ignores the file. Set `POLAR_TOKEN_DIR` to use another folder.

## Gmail

Polar holds the Gmail credentials once, on the server. They do not depend on a Claude account.
Without them, every `polar mail …` command and `polar ask email` exit 2 with
«Gmail no está conectado: corre polar mail auth».

Files in `~/polar/data/` (`deploy/install.sh` never overwrites `data/`):
`google-client.json` (OAuth client) and `google-token.json` (mode 0600, refreshes by itself).
Scopes: `gmail.readonly`, `gmail.compose`, `gmail.send`.

One-time setup:

1. In the Google Cloud console, create a project or use an existing one.
2. Enable the Gmail API (APIs & Services, Library).
3. Set up the OAuth consent screen. Choose «Internal» if the account is in a Workspace. Add the three scopes.
   (External + «Testing»: add your address as a test user; the token then expires after 7 days.)
4. Create credentials: OAuth client ID, type «Desktop app». Download the JSON.
5. Copy it: `scp client.json <server>:~/polar/data/google-client.json`
   then `ssh <server> chmod 600 '~/polar/data/google-client.json'`.
6. Run `polar mail auth`. Polar prints a consent URL. Open it in the laptop browser and allow access.
   The browser then shows a «localhost» error page. This is normal. Copy the full URL from the address bar
   (or only the `code=` value) and paste it at the prompt. Polar saves the token. No browser opens on the server.

Commands (JSON output):

```sh
polar mail search "from:ana newer_than:7d" [--max 20]   # id, threadId, from, to, subject, date, snippet
polar mail thread <threadId>                            # messages: from, to, cc, date, subject, body, message_id
polar mail draft --thread <threadId> --text-file F [--cc a@example.com]   # Gmail draft reply; prints {"draft_id"}
polar ask email --thread <threadId> --title T --context T --text-file F [--cc a@example.com]
polar thread <channel> <thread_ts>                      # Slack thread, JSON lines, same fields as `polar inbox`
#   rows carry sender_id and sender_name (real name, cached 7 days in slack-users.json; `polar inbox` too);
#   a voice clip in `files` has `transcript` (from the Slack captions, or the preview with « …») when Slack made one
```

The `email` card works like a `reply` card: it quotes the last message of the thread, and has Enviar, Editar,
Descartar and Pedir cambios. Text is Markdown; Polar sends plain text plus simple HTML, in the same thread, with
`In-Reply-To` and `References`. The sent card shows the Gmail link, and `polar status <id>` returns
`permalink`, `message_id` and `thread_id`. Text limit: 2600 characters, like a reply card.

The laptop `polar` wrapper reads `--text-file` only for `ask`. For `mail draft` use
`polar mail draft --thread T --text-file /dev/stdin < file`. `polar mail auth` reads the pasted URL from stdin.

## Personal Gmail (read-only)

The owner's personal mailbox gives a card only when a person waits for their answer or a date is about to pass. No
digest; a quiet day gives no card. It is apart from the work mailbox: scope `gmail.readonly` only, files
`google-client-personal.json`, `google-token-personal.json` (0600) and `personal-mail-state.json` in `POLAR_DATA_DIR`,
and it never uses the work token. Authorization is done outside this command. Times are Mexico City.

```sh
polar mail personal status            # connected or not, last check
polar mail personal check [--dry-run] # one run; --dry-run writes no card and no state, and prints counts only
                                      # (--show-titles adds the titles)
polar mail personal install           # on the Polar host: write the LaunchAgent and load it (run again any time)
polar mail personal uninstall
```

To start the job: deploy this code, authorize the mailbox, try `check --dry-run`, then in a session of the host's
desktop user run `bin/polar mail personal install` in `~/polar`.

- **Who can wait**: code decides. The sender is proven (Google's check), wrote to the owner («To»), is not automated,
  the owner knows the address (wrote in the thread or to it before) and the mail is 4 hours old.
- **Dates**: any proven sender, also a no-reply invitation. The card comes 3 days before.
- One `claude -p` call a run (no tools, `sonnet`, login of the user), at most 10 threads; its answer only says
  `waits`, `due` and `what`. Mail text is data. A message with 2 bad verdicts is set aside.
- Cards: at most 3 new ones a day, the most urgent first, and 3 more only for a date of today or tomorrow; the rest
  waits. One open card per thread. A message with an «espera tu respuesta» card gets one «Vence» card when its date
  comes near, unless the owner closed it. «Recuérdame mañana» sends it again after 09:00. An answer in Gmail
  withdraws the open card. At the first run, mail older than 3 days makes no «espera tu respuesta» card.
- Quota: Gmail calls are spaced and retried on a rate limit; a run reads at most 40 threads and the rest waits.
- A dead token, or 3 failed runs in a row, gives one card for that outage; a good run withdraws it. `status` shows
  `token` (ok, dead, missing), the last good run and the last error.
- The cards are for the owner only: requester `personal-mail` is in `db.PRIVATE_REQUESTERS`, so `polar list` (and with
  it `polar-notify`, the bus and the router) and the revise digest leave them out, and text written on them starts no
  task.
- Job: `deploy/com.example.polar-personal-mail.plist` (every 30 min, 08:00–21:00). `install.sh` does not load it (use
  `install` above). It exits 1 on a failed read or after 3 failed runs in a row, 2 when the token is dead or missing.

| Variable | Default | Meaning |
|---|---|---|
| `POLAR_PERSONAL_DOMAINS` | empty | Own domains that forward to this Gmail, separated by spaces: mail to them counts as sent to the owner. Set it in the LaunchAgent, then `install` again. |
| `POLAR_PERSONAL_CLAUDE` | `claude` on `PATH`, else `~/.local/bin/claude` | The `claude` binary. |
| `POLAR_PERSONAL_MODEL` | `sonnet` | The model of the one call. |

## Status message and lost steers

- Each owner task has one status message (`tasks.status_ts`, `status_text`). Recibido, route, queue, start, pause and
  Terminó edit it in place (`Tasks.status_line`); same text means no Slack call. A tick step fixes «sin informe
  todavía» when the report arrives (24 h).
- A steer (owner text in a card or task thread) goes to a session or fails with a «⚠️ Tu mensaje no llegó…» line.
  Parked or done server sessions get it through `agent-bus deliver`. `Tasks.sweep_steers` takes any steer the laptop
  relay left for 3 polls (`POLAR_RELAY_POLL`, default 20 s). Steers older than 24 h become `expired` with no message.

## Web-first delivery

`POLAR_DELIVERY=web` (default `dm`) stops the card DMs. A pending card becomes `shown` (a report, `noted`) with no
`dm_channel` and no `dm_ts`; the owner's web page shows it. «Pendientes» and the group Go do nothing. Instead, `Polar.sync_reminders`
(in `tick`) sends one DM that lists the open action cards (never reports) at 30 min, 1 h and 4 h of age, each once:
`⏰ 1 h · title → <POLAR_WEB_URL/?c=id|Abrir>`. A card already past several ages gets only the highest. No reminder from
22:00 to 08:00 in `POLAR_TZ` (default UTC); at 08:00 one message lists what crossed an age at night.
State is the meta key `reminders` (`sent`: card → highest minutes sent; `msgs`: channel, ts, card ids). A message is
deleted when none of its cards is open. Switch back with `POLAR_DELIVERY=dm`.
`POLAR_SLACK_REMINDERS=off` (default `on`) stops the reminder DMs too; the owner's web page pushes to the phone instead. Old
reminders are still deleted when their cards close.
