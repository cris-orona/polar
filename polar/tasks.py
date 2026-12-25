"""Owner tasks from Slack DMs: parse messages, start Claude sessions in tmux, relay steering.

The owner writes to Polar in a DM. A top-level message is a task. A thread reply is steering.
`→ 3 text` steers laptop tab 3. Polar starts each task as `task-<id>` in tmux on this machine.
All outside calls (tmux, vm_stat) go through `Tasks.sh`, so tests replace them."""
from __future__ import annotations

import calendar
import json
import logging
import os
import re
import shlex
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from polar import alarm, blocks, db, files, place

log = logging.getLogger("polar")

# Name of the always-on host. It shows in owner texts («en <name>») and is stored as the task host.
# Unset: «el servidor» in texts and `server` as host (POLAR_SERVER_NAME).
SERVER_NAME = (os.environ.get("POLAR_SERVER_NAME") or "").strip()
SERVER_LABEL = SERVER_NAME or "el servidor"
# The host value stored on a task that runs on the always-on server (same rule as the `host` column default).
SERVER_HOST = "".join(c for c in (SERVER_NAME or "server") if c.isalnum() or c in "-_.") or "server"
# launchd label of the coord-tick agent: the watchdog text tells the owner how to kick it.
COORD_TICK_LABEL = os.environ.get("POLAR_COORD_TICK_LABEL") or "coord-tick"
# Folder trust. Each root is a folder in ~ (POLAR_TRUST_ROOTS, a comma list; default the two area folders). Never a
# folder in POLAR_TRUST_DENY (default `oss`, where code from others is cloned), never ~ itself, never "/".
# Keep the same list in any other tool that pre-accepts folder trust.
TRUST_ROOTS = tuple(x.strip() for x in (os.environ.get("POLAR_TRUST_ROOTS") or "work,personal").split(",") if x.strip())
TRUST_DENY = tuple(x.strip() for x in (os.environ.get("POLAR_TRUST_DENY") or "oss").split(",") if x.strip())
# `where_hint` of a row that has no machine yet. Tasks.pick_place chooses it when the task enters the queue.
DEFAULT_WHERE = "server"
# The machine of a task that names none (POLAR_DEFAULT_WHERE=server or laptop). Unset: Polar chooses.
SET_WHERE = (os.environ.get("POLAR_DEFAULT_WHERE") or "").strip().lower()
AUTO_GRACE = 60  # seconds the laptop has to claim a task that Polar placed there by itself


def in_trust_roots(path: Path, home: Path) -> bool:
    real, rhome = Path(os.path.realpath(path)), Path(os.path.realpath(home))
    if real in (rhome, Path("/")):
        return False
    for n in TRUST_DENY:
        d = Path(os.path.realpath(rhome / n))
        if real == d or d in real.parents:
            return False
    return any(real == r or r in real.parents for r in (Path(os.path.realpath(rhome / n)) for n in TRUST_ROOTS))


def trust_keys(path: Path, home: Path) -> List[str]:
    """The ~/.claude.json `projects` keys to trust for a start in `path`: the folder, its Git root and, for a git
    worktree, the main checkout root (Claude Code may key by either). A key outside the trusted roots is dropped."""
    real = os.path.realpath(path)
    keys = [str(path), real]

    def git(*a: str) -> str:
        r = subprocess.run(["git", "-C", real, *a], capture_output=True, text=True, timeout=10)
        return r.stdout.strip() if r.returncode == 0 else ""
    try:
        top, common = git("rev-parse", "--show-toplevel"), git("rev-parse", "--git-common-dir")
        if top:
            keys.append(os.path.realpath(top))
        if common:
            common = os.path.realpath(os.path.join(real, common))
            if os.path.basename(common) == ".git":
                keys.append(os.path.dirname(common))
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    out: List[str] = []
    for k in keys:
        if k not in out and (k == str(path) or in_trust_roots(Path(k), home)):
            out.append(k)
    return out


# The folder of a new session, by the kind of work. `work` runs in ~/work, where a shared team memory may read each
# prompt. Any other work (own tools, private life) runs in ~/personal: no git repo and not under ~/work, so that
# memory reads nothing there. One row per area; the env override is for tests and the default is the folder in
# the home of the machine.
AREAS = {"work": ("POLAR_WORK_DIR", "work"), "personal": ("POLAR_PERSONAL_DIR", "personal")}
DEFAULT_AREA = "work"
TITLE_MAX = 60
MIN_ITEMS = 3
MAX_ITEMS = 40
MAX_ITEM_CHARS = 300
TYPE_DONE_AGE = 600          # seconds a line that a later one finished waits for its own retry
# A line up to 4,000 characters goes in one `send-keys`: that was the old cap (MAX_STEER_CHARS), so this size is known
# to work in the input box of the agent CLI. Several parts in a row are not tested there: only a longer line uses them.
TYPE_WHOLE = 4000
TYPE_CHUNK = 3000            # characters of one `tmux send-keys`: tmux refuses a command over 16 KB
MAX_CARD_QUOTE = 1500
RELAY_POLL = 20.0            # seconds: the laptop relay (server-tasks, run by slack-watch) polls `polar steers`
STEER_EXPIRE = 24 * 3600     # a steer that nobody took in this time is stale: no message
SLOT_GRACE = 300             # seconds a new task-* tmux session holds a slot before the bus knows it
OWNER_BUDGET = 8             # seconds in all for the thread-owner lookup (it runs on the event thread)
BUS_START_TIMEOUT = 20      # seconds for agent-bus start-flag: it may check the weekly model limit
BUS_QUICK_TIMEOUT = 10      # seconds for a bus read (owners, session, lineage): a failure falls back
BUS_TIMEOUT = 120            # seconds for `agent-bus deliver` (it may resume a session)
BUS_ANSWER_WAIT = 60         # seconds that a card answer waits for a bus that does not respond; then Polar types it
BUS_ROW_WAIT = 300           # seconds that an answer for a resumed task (task-w<sid8>) waits for its bus row; then Polar types it
BUS_ROWS = 500               # newest bus deliveries that are read to see if an answer went that way
SENDING_STALE = 600          # a steer claimed this long ago and never finished: tell the owner
NO_REPORT_TEXT = "✅ Terminó · sin informe todavía"
ROUTER_HAS_IT = "↪️ La sesión no tiene una pantalla abierta. Se lo pasé al router para que la encuentre."
PERMALINK = re.compile(r"https://[\w.-]+\.slack\.com/archives/([A-Z][A-Z0-9]+)/p(\d{16})(\?[^\s>|)]*)?")
THREAD_TS_PARAM = re.compile(r"[?&]thread_ts=(\d+\.\d+)")
OWNER_REASON = "dueño del hilo"
STATUS_TIMEOUT = 120         # seconds for `status-answer`
STATUS_MAX_CHARS = 300       # a longer text is a task, not a status question
STATUS_FOLLOW_UP = "Pregúntale a la sesión"
STATUS_REQUESTER = "status-answer"
STATUS_RE = re.compile(
    r"c[oó]mo\s+(?:va|vamos|van|anda|andamos|andan)\b|en\s+qu[eé]\s+(?:va|vamos|qued[oó])\b"
    r"|qu[eé]\s+pas[oó]\s+con\b|qu[eé]\s+tal\s+(?:va|van|vamos)\b|c[oó]mo\s+qued[oó]\b"
    r"|\bstatus\s+(?:de|del|of|on)\b|\bavance\s+(?:de|del)\b|\bhow\s+is\b|\bhow['’]?s\b"
    r"|\bwhere\s+are\s+we\s+(?:with|on|at)\b|\bany\s+(?:news|updates?)\s+(?:on|about)\b", re.I)
STATUS_FUTURE_RE = re.compile(r"c[oó]mo\s+(?:va|vamos|van)\s+a\b|\bgoing\s+to\b", re.I)  # «cómo vamos a hacer»: a plan, not a status
STATUS_WORK_RE = re.compile(
    r"\b(?:haz|hazlo|hazla|implementa|impl[eé]mentalo|impl[eé]mentala|crea|cr[eé]alo|arregla|arr[eé]glalo|construye|"
    r"constr[uú]yelo|manda|m[aá]ndalo|env[ií]a|env[ií]alo|corre|c[oó]rrelo|sube|s[uú]belo|cambia|c[aá]mbialo|"
    r"agrega|ag[rr]egalo|quita|qu[ií]talo|borra|b[oó]rralo|prepara|prep[aá]ralo|revisa|rev[ií]salo|"
    r"escribe|ejecuta|despliega|publica|actualiza|migra|elimina|a[nñ]ade|"
    r"implement|ship|delete|remove|create|send|write|add|make|"
    r"(?:fix|build|deploy|merge|change|update|run)\s+(?:it|this|that|them))\b", re.I)  # noun-like verbs only with an object


def is_status_question(text: str) -> bool:
    """A short text that asks how something stands. Polar answers it from the bus and Polar facts, no session.
    One question only: a text with more questions («How's that doing? Does X redirect to Y?») needs a session."""
    t = (text or "").strip()
    return (0 < len(t) < STATUS_MAX_CHARS and t.count("?") <= 1 and bool(STATUS_RE.search(t))
            and not STATUS_FUTURE_RE.search(t) and not STATUS_WORK_RE.search(t))
SESSION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


# Scripts that read the owner's text on their own cards with «polar status»: it starts no task. They are not
# sessions, so has_session() stays False for them and nothing tries to deliver to them.
SELF_READERS = ("memory-notice",) + db.PRIVATE_REQUESTERS


def has_session(who: Optional[str]) -> bool:
    """True when something reads the answer of a card with this requester. It is the rule of polar-notify:
    «<session id> <pane>» or «prod-op <op> <session id> …» names a Claude session, and the release desk reads its
    own cards. A script name («watchdog»), «unknown-session», a short id or an empty text has no reader."""
    parts = (who or "").split()
    if parts[:1] == ["prod-op"]:
        parts = parts[2:]
    return bool(parts) and (parts[0] == "release-desk" or bool(SESSION_ID.fullmatch(parts[0])))


def real_requester(who: Optional[str]) -> str:
    """«prod-op <op> <session> <pane>» names the session after the op id: return «<session> <pane>»."""
    parts = (who or "").split()
    return " ".join(parts[2:]) if parts[:1] == ["prod-op"] else (who or "").strip()


def card_has_reader(req: Optional[Dict[str, Any]]) -> bool:
    """True when a session reads the owner's text on this card. An «Abrir agente» card never has a reader: the
    router run that made it ended when it sent the card, even when Polar wrote that run's session id on it."""
    return bool(req) and not req.get("agent_where") and has_session(req.get("requester"))


def reads_own_cards(req: Optional[Dict[str, Any]]) -> bool:
    """True when the script that made the card reads the owner's text itself. An «Abrir agente» card never does."""
    return bool(req) and not req.get("agent_where") and (req.get("requester") or "").split()[:1] in (
        [name] for name in SELF_READERS)
OWNER_DM = os.environ.get("POLAR_OWNER_DM") or "D0000000000"  # the owner's DM channel with the bot
LEADER_RESULT_ROWS = 1000   # how many of the newest bus messages leader_results reads
FOLLOW_BUS_EVERY = 60        # seconds between two runs of follow_bus (one bus call each)
TAKE_BACK_AFTER = 600        # a claim this old, with a laptop away for this long, whose session never began
TAKE_BACK_CONFIRM = 300      # it is taken back when a look this many seconds after the first says the same
FOLLOW_BUS_EDITS_MAX = 10    # Slack edits that one follow_bus run may make; the rest waits for the next run
FOLLOW_BUS_DAYS = 30         # how far back the bus sessions call looks
CLOSE_GRACE = 120            # a bus close counts only after 2 min (a handoff successor may not exist yet)
REVIVE_DAYS = 3              # a done task whose session runs again shows «running» for 3 days after it ended
FOLLOW_QUIET = 120           # follow_bus leaves a row alone for 2 min after any other change
LAPTOP_CLOSE_GRACE = 600     # a laptop task is «done» by the bus only 10 min after the session ended
COORD_CHECK_EVERY = 300      # seconds between two looks at the coord-tick heartbeat
COORD_STALE = 15 * 60        # coord-tick ticks every 20 s: 15 min without a beat means it stopped
COORD_PUSH_REPEAT = 360      # minutes: while it stays stopped the phone rings again after this long
COORD_ALARM = "coord-tick:stopped"  # alarm key; a second watcher that uses it too rings only once
COORD_RANG = "coord_rang"    # meta: looks left that send «Ya volvió»; only after Polar itself rang «Se paró»
COORD_CLEAR_LOOKS = 3        # the command runs detached, so its result is not known; it sends the notice once per ring
COORD_REPEAT = 2 * 3600      # at most one alarm DM per 2 h while it stays stopped
CATCHUP_EVERY = 300          # seconds between two catch-up reads of the owner's DM (top level)
CATCHUP_THREADS_EVERY = 900  # seconds between two catch-up reads that also read the open threads
CATCHUP_SETTLE = 20          # a message younger than this may still arrive as a live event
CATCHUP_PAGES = 3
CATCHUP_TASK_DAYS = 2
CATCHUP_MAX_AGE = 24 * 3600   # a round never reads further back than this
CATCHUP_MAX_THREADS = 25      # one Slack call per thread: stay far under the rate limit
UNSURE_WHY = "el bus no contestó a tiempo; puede que sí llegara"
OPEN_TASK_STATUSES = ("triage", "matched", "confirm", "routed", "answering", "queued", "running", "parked")
PRE_RUN_STATUSES = ("triage", "matched", "confirm", "routed", "answering", "queued")  # no session yet: a steer waits
ARROW = re.compile(r"^\s*(?:→|->)\s*(\d+)\b[\s:.\-]*(.*)$", re.S)
ITEM_PREFIX = re.compile(r"^\s*(?:[-*•–]|\d+[.)])\s+")
FINAL = ("sent", "chosen", "discarded", "expired", "failed", "answered", "skipped", "revise", "replaced")

ONLY_FILES = "Revisa los archivos adjuntos."
OK_SUBTYPES = (None, "file_share")  # a message with a file comes as subtype file_share

ANSWER_RULE = ("To answer the owner's question, use `polar report --card --thread {thread} --channel {channel} "
               "--requester …` (he reads it in the thread and in Mando). `polar ask reply` is only for a "
               "message to ANOTHER person.")

RESUME_PROMPT = ("El dueño pidió reanudar desde Polar. Retoma donde quedaste y termina con polar report. "
                 + ANSWER_RULE.format(thread="<thread>", channel="<channel>"))
NO_THREAD_ARG = re.compile(r"--thread\s+(?=--)")


def fill_thread(template: str, thread: Optional[str], **kw: Any) -> str:
    """Format a brief that holds `--thread {thread} `. A task with no Slack thread gets no `--thread` flag."""
    out = template.format(thread=thread or "", **kw)
    return out if thread else NO_THREAD_ARG.sub("", out)


MODEL_FLAG_RE = re.compile(r"(?:--model ([A-Za-z0-9._:\[\]-]+))?(?:(?:^| )--effort (low|medium|high|xhigh|max))?")
TIERS = ("routine", "build")  # the router's answer on the kind of work: routine starts on Sonnet, build on Opus
EFFORTS = ("low", "medium", "high", "xhigh", "max")  # the levels of `claude --effort`
TIER_EFFORT = {"build": "high", "routine": "medium"}  # as in agent-bus: used here when the bus names no effort
START_FALLBACK = "--model opus "  # the bus did not answer: never start with no flag (see start_model_flag)


def want_effort(effort: Optional[str], tier: Optional[str]) -> str:
    """The effort of a session when the bus names none: the asked level, else the default of the tier, else ""."""
    return effort if effort in EFFORTS else TIER_EFFORT.get(tier or "", "")


def parse_model_flag(rc: Optional[int], out: str, fallback: str, effort: str = "") -> str:
    """The `--model M --effort E ` flags (each optional) in an answer of `agent-bus start-flag` or `resume-flag`.
    An empty line: no model flag. A failed call or odd text: `fallback`. `effort`: the level to add when the answer
    has none (an older bus, or no good answer)."""
    m = MODEL_FLAG_RE.fullmatch((out or "").strip()) if rc == 0 else None
    model = fallback if m is None else "--model %s " % shlex.quote(m.group(1)) if m.group(1) else ""
    level = (m.group(2) if m else "") or effort
    return model + ("--effort %s " % level if level else "")


# Path of the polar command inside a task session. POLAR_TASK_RULES adds your own rules to the brief (after «no browser»).
POLAR_BIN = os.environ.get("POLAR_BIN") or "~/polar/bin/polar"

def _extra_rules() -> str:
    """POLAR_TASK_RULES goes right after «no browser». It may start with «;» or «.»; else a «. » is added."""
    x = (os.environ.get("POLAR_TASK_RULES") or "").strip()
    if not x:
        return "."
    return x if x[0] in ";.," else ". " + x


BRIEF = (
    "Owner task from Polar (task {id}): {text}\n\n"
    "Rules: read ~/.claude/CLAUDE.md. You run on {where}: no browser{extra_rules} "
    "Start with memory recall, then investigate. "
    "A card that asks the owner to approve or choose must explain the proposal in the card: --text-file with what it is, what changes for whom, a real example and the risk (5-8 lines, Spanish), plus --link to the PR or doc. Never send him to the terminal. "
    "Send reading-heavy work (repo exploration, log scans, wide queries) to subagents on Sonnet "
    "(general-purpose is Sonnet; pass model: \"sonnet\" to Explore); keep decisions and critical edits here. "
    "Ask the owner only through `{polar_bin} ask ... "
    "--requester \"{session} task-{id}\"` (with no channel or thread flag) so the answer is typed into this session. "
    + ANSWER_RULE + " "
    "If a step needs the laptop (browser, a laptop-only MCP), hand it off: polar handoff --title T --text-file F --requester \"<your session id> <your tmux name>\"; the laptop session sends you the result. "
    "When you finish (or stop for good), send one report: polar report --title \"<qué quedó, en español>\" "
    "--text-file <md> --card [--link \"PR=<url>\"] [--link \"Documento=<url>\"] [--file <pdf>] --requester <same as above>. "
    "The report is in Spanish and starts with the answer. Line 1 is `Resultado: <one sentence: the direct answer to his "
    "request, or the verdict>`; if he asked a question, that sentence answers it. Then at most 6 lines with what matters "
    "to him: what is in staging or production, what is left and who has it. The details come after, under headings: "
    "tables, numbers, what you checked and did not check (`Qué revisé y qué no` is required). "
    "Do not repeat his request at the top. polar report refuses a report whose first line is not the result line. "
    "Example: `Resultado: Sí, podemos continuar. Todos los agentes están en la cuenta de trabajo y ninguno está "
    "detenido por límite.` "
    "Put documents and artifacts as links (PR, Wiki, claude.ai artifact) or --file for a PDF; never only a local path."
)

# Added to the brief of a task the router triaged as routine (it starts on Sonnet).
ROUTINE_LINE = (
    " This task was triaged as routine and runs on Sonnet. If it needs a code change, a migration, or money or "
    "permission logic, give that part to a subagent whose description has an `[opus: <reason>]` tag, and say in "
    "the report that the task was not routine."
)


# -- parsing ---------------------------------------------------------------
def clip_title(text: str) -> str:
    first = (text.strip().splitlines() or [""])[0].strip()
    return first if len(first) <= TITLE_MAX else first[: TITLE_MAX - 1] + "…"


TOPIC_PROMPT = (
    "Divide esta transcripción de una nota de voz en los temas distintos que menciona. Un tema es una tarea o "
    "petición separada. Si todo es un solo tema, devuelve uno. Responde SOLO con JSON estricto: "
    '{"topics":[{"title":"<máximo 70 caracteres, en español>","text":"<todo el contenido de ese tema>"}]}'
    "\n\nTranscripción:\n")
TOPIC_TIMEOUT = 90
MAX_TOPICS = 10
AUDIO_MIN_ITEMS = 2  # a voice note with 2 topics is a pick list; a typed list needs MIN_ITEMS


def parse_topics(out: str) -> List[Dict[str, str]]:
    """The topics in the answer of `claude -p --output-format json`. [] on anything odd."""
    try:
        data = json.loads((out or "").strip())
        if isinstance(data, dict) and "topics" not in data and isinstance(data.get("result"), str):
            data = data["result"]
        if isinstance(data, str):
            raw = data.strip()
            data = json.loads(raw[raw.find("{"):raw.rfind("}") + 1])
        topics = []
        for t in data["topics"][:MAX_TOPICS]:
            title, text = " ".join(str(t["title"]).split()), str(t["text"]).strip()
            if title and text:
                topics.append({"title": title[:70], "text": text})
        return topics
    except Exception:
        return []


def split_items(text: str) -> List[str]:
    """Return the items of a list-like message, or [] when it is not a list."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if len(lines) < MIN_ITEMS or len(lines) > MAX_ITEMS:
        return []
    items = [ITEM_PREFIX.sub("", ln).strip() for ln in lines]
    if any(not it or len(it) > MAX_ITEM_CHARS for it in items):
        return []
    return items


def parse_free_gb(vm_stat_out: str) -> Optional[float]:
    """Free + inactive + speculative memory in GB from `vm_stat` output."""
    m = re.search(r"page size of (\d+) bytes", vm_stat_out)
    size = int(m.group(1)) if m else 4096
    pages = 0
    found = 0
    for key in ("free", "inactive", "speculative"):
        mm = re.search(r"Pages %s:\s+(\d+)" % key, vm_stat_out)
        if mm:
            pages += int(mm.group(1))
            found += 1
    return pages * size / 1024 ** 3 if found else None


def _find(name: str, extra: Tuple[str, ...] = ()) -> Optional[str]:
    for d in extra:
        p = os.path.join(os.path.expanduser(d), name)
        if os.access(p, os.X_OK):
            return p
    return shutil.which(name, path=os.pathsep.join(
        [os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))


def env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return default


def default_sh(argv: List[str], timeout: float = 15) -> Tuple[Optional[int], str]:
    """Run a command. Return (exit code, stdout). Return (None, "") when it cannot run."""
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout
    except Exception:
        return None, ""


HANDOFF_SID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")  # a Claude session id in --requester
HANDOFF_STEP_KEY = re.compile(r"next([1-3]?)")  # --approved <report>:next or :next2, a follow-up the owner started
HANDOFF_APPROVAL_DAYS = 7  # an approval card older than this does not open a write step of a handoff
LEADER_MARK = "leader:"  # msg_ts of a `polar task-open` task: a claim overwrites `requester`, nothing changes msg_ts
HERE_BETTER = "En %s: ahí viven estas herramientas" % SERVER_LABEL
LAPTOP_FULL = "En %s: laptop con sus lugares ocupados" % SERVER_LABEL
BOTH_FULL = "Espera lugar: la laptop no la tomó y %s está lleno" % SERVER_LABEL
LEADER_LANE = "leader"  # the bus lane of the leader session. Not from the environment: the caller sets its own
LEADER_LANE_TIMEOUT = 5  # seconds for `agent-bus lane who`
LEADER_OPEN_MAX = 8  # tasks of the leader that wait or run at once on ONE machine: 8 on the server, 8 on the laptop


class Tasks:
    def __init__(self, conn: Any, bot: Any, owner_id: str,
                 sh: Optional[Callable[..., Tuple[Optional[int], str]]] = None,
                 sleep: Callable[[float], None] = time.sleep,
                 fetch: Optional[files.Fetch] = None) -> None:
        self.conn = conn
        self.bot = bot
        self.owner_id = owner_id
        self.sh = sh or default_sh
        self.fetch = fetch  # None: files.download (Slack, bot token then user token)
        self.sleep = sleep
        self._coord_checked = time.time()  # first look after COORD_CHECK_EVERY: coord-tick beats again after a reboot
        self._back_at: Optional[float] = None  # monotonic time of the last take_back run
        self._lost: Dict[Tuple[str, str], float] = {}  # (task id, session) -> monotonic time first seen lost
        self._looks: Optional[Dict[str, Any]] = None  # the look at the laptop of this tick (None: no tick runs)
        self._results_at: Optional[float] = None  # monotonic time of the last leader_results run
        self._follow_at: Optional[float] = None  # monotonic time of the last follow_bus run; None: not run yet
        self._coord_alert_at: Optional[float] = None  # when the last alarm went; None: no alarm open
        self.intake: Callable[[Dict[str, Any]], Any] = self.on_message  # Polar sets its own entry here
        self._type_fails: Dict[str, int] = {}  # request id -> failed tries to type its answer
        self._audio_busy: set = set()  # message ts whose voice note is being transcribed
        self._catchup_at: Optional[float] = None          # last catch-up round; None: not run yet
        self._catchup_threads_at: Optional[float] = None  # last round that read threads
        self.spawn: Callable[[Callable[[], Any]], Any] = lambda fn: threading.Thread(
            target=fn, daemon=True).start()  # tests replace it

    # -- config ------------------------------------------------------------
    def max_tasks(self) -> int:
        return int(env_float("POLAR_TASK_MAX", 4))

    def min_free_gb(self) -> float:
        return env_float("POLAR_TASK_MIN_FREE_GB", 2.5)

    def work_dir(self, area: Optional[str] = None) -> Path:
        env, name = AREAS.get(area or DEFAULT_AREA) or AREAS[DEFAULT_AREA]
        work = Path(os.environ.get(env) or Path.home() / name).expanduser()
        if os.path.realpath(work) in (os.path.realpath(Path.home()), "/"):  # ~ and "/" are never a start folder
            return Path.home() / "work"
        return work

    def area_of_session(self, session_id: str) -> str:
        """The area of the Polar task that started `session_id` (DEFAULT_AREA when Polar did not start it)."""
        row = self.conn.execute("SELECT area FROM tasks WHERE kind='task' AND session_id=? ORDER BY created_at DESC"
                                " LIMIT 1", (session_id,)).fetchone() if session_id else None
        area = row["area"] if row else None
        return area if area in AREAS else DEFAULT_AREA

    def claude_bin(self) -> Optional[str]:
        return os.environ.get("POLAR_CLAUDE_BIN") or _find("claude", ("~/.local/bin",))

    def tmux_bin(self) -> str:
        return os.environ.get("POLAR_TMUX_BIN") or _find("tmux", ("/opt/homebrew/bin",)) or "tmux"

    def laptop_grace(self, auto: Any = False) -> float:
        grace = env_float("POLAR_LAPTOP_GRACE", 120)
        return min(grace, AUTO_GRACE) if auto else grace

    def status_answer_on(self) -> bool:
        return os.environ.get("POLAR_STATUS_ANSWER", "on").strip().lower() != "off"

    def status_bin(self) -> str:
        return os.environ.get("STATUS_ANSWER_BIN") or str(Path.home() / ".local/bin/status-answer")

    def triage_on(self) -> bool:
        return os.environ.get("POLAR_TRIAGE", "1") != "0"

    def triage_timeout(self) -> float:
        return env_float("POLAR_TRIAGE_TIMEOUT", 300)

    def confirm_timeout(self) -> float:
        return env_float("POLAR_CONFIRM_TIMEOUT", 600)

    def plan_timeout(self) -> float:
        return env_float("POLAR_PLAN_TIMEOUT", 600)

    def parked_dir(self) -> Path:
        return Path(os.environ.get("POLAR_PARKED_DIR")
                    or Path.home() / ".local/state/agent-bus/parked").expanduser()

    def notices_on(self) -> bool:
        """True when Polar posts a Slack notice for each task (head, status line, «Terminó»). Env POLAR_TASK_NOTICES
        on/off wins. Unset: off in web delivery (Mando and the report card carry the task), on otherwise."""
        v = (os.environ.get("POLAR_TASK_NOTICES") or "").strip().lower()
        if v in ("on", "1", "yes", "true"):
            return True
        if v in ("off", "0", "no", "false"):
            return False
        return (os.environ.get("POLAR_DELIVERY") or "dm").strip().lower() != "web"

    # -- Slack helpers -----------------------------------------------------
    def say(self, channel: str, thread_ts: Optional[str], text: str,
            blocks_: Optional[List[Dict[str, Any]]] = None) -> Optional[str]:
        try:
            kw: Dict[str, Any] = {"channel": channel, "text": text}
            if thread_ts:
                kw["thread_ts"] = thread_ts
            if blocks_:
                kw["blocks"] = blocks_
            return self.bot.chat_postMessage(**kw)["ts"]
        except Exception as exc:
            log.error("task notice failed: %s", _code(exc))
            return None

    def status_line(self, tid: Optional[str], text: str, blocks_: Optional[List[Dict[str, Any]]] = None) -> bool:
        """The one status message of a task: post it once, then edit it in place (an edit sends no notification).
        Skip Slack when the text is the same. When the edit fails, or an old task has no message yet, post a new
        one. Return True when the owner can read `text`."""
        t = self.get(tid) if tid else None
        if not t:
            return False
        if not self.notices_on():
            if t.get("status_text") != text:
                self.update(tid, status_text=text)  # keep the state; post and edit nothing
            return True
        if t.get("status_ts") and t.get("status_text") == text:
            return True
        bl = blocks_ or [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]
        if t.get("status_ts"):
            try:
                self.bot.chat_update(channel=t["channel"], ts=t["status_ts"], text=text, blocks=bl)
                self.update(tid, status_text=text)
                return True
            except Exception as exc:
                log.warning("status edit failed for task %s, posting a new one: %s", tid, _code(exc))
        ts = self.say(t["channel"], t["thread_ts"], text, blocks_)
        if not ts:
            return False
        self.update(tid, status_ts=ts, status_text=text)
        return True

    def report_for(self, t: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        """The newest report card of the session of a task, or None. Only a report made after the task started: a
        task sent to a session that already ran must not show an older report of that session."""
        sql = "SELECT * FROM requests WHERE kind='report' AND created_at>=? AND (requester LIKE ?"
        args: List[Any] = [t.get("created_at") or "", "%task-" + t["id"]]
        if t.get("session_id"):
            sql += " OR requester LIKE ?"
            args.append(t["session_id"] + "%")
        r = self.conn.execute(sql + ") ORDER BY created_at DESC, rowid DESC LIMIT 1", args).fetchone()
        return dict(r) if r else None

    def done_text(self, t: Dict[str, Any]) -> str:
        r = self.report_for(t)
        if not r:
            return NO_REPORT_TEXT
        url = blocks.report_web_url(r["id"])
        if not url and r.get("dm_channel") and r.get("dm_ts"):
            url = blocks.SLACK_URL + "/archives/%s/p%s" % (r["dm_channel"], r["dm_ts"].replace(".", ""))
        title = clip_title(r["title"])
        if not url:
            return "✅ Terminó: %s" % title
        safe = title.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace("|", "/")
        return "✅ Terminó: <%s|%s>" % (url, safe)

    def finish_line(self, t: Dict[str, Any]) -> None:
        self.status_line(t["id"], self.done_text(t))

    def refresh_final(self) -> None:
        """A task that ended before its report came shows «sin informe todavía». Fix the line when the report
        arrives, for tasks that ended in the last 24 hours."""
        cutoff = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
        for t in self.conn.execute(
                "SELECT * FROM tasks WHERE kind='task' AND status='done' AND status_ts IS NOT NULL"
                " AND status_text=? AND COALESCE(finished_at, updated_at)>=?", (NO_REPORT_TEXT, cutoff)).fetchall():
            t = dict(t)
            text = self.done_text(t)
            if text != NO_REPORT_TEXT:
                self.status_line(t["id"], text)

    # -- rows --------------------------------------------------------------
    def get(self, tid: str) -> Optional[Dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM tasks WHERE id=?", (tid,)).fetchone()
        return dict(r) if r else None

    def rows(self, kind: str, *statuses: str) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM tasks WHERE kind=?"
        args: List[Any] = [kind]
        if statuses:
            sql += " AND status IN (%s)" % ",".join("?" * len(statuses))
            args += list(statuses)
        sql += " ORDER BY created_at, rowid"
        return [dict(r) for r in self.conn.execute(sql, args).fetchall()]

    def update(self, tid: str, **fields: Any) -> None:
        fields["updated_at"] = db.now_iso()
        self.conn.execute("UPDATE tasks SET %s WHERE id=?" % ", ".join(k + "=?" for k in fields),
                          list(fields.values()) + [tid])

    def _insert(self, kind: str, status: str, title: str, text: str, channel: str,
                thread_ts: Optional[str], msg_ts: Optional[str], **extra: Any) -> Optional[str]:
        tid = uuid.uuid4().hex[:8]
        now = db.now_iso()
        cols = dict(id=tid, kind=kind, status=status, title=title, text=text, channel=channel,
                    thread_ts=thread_ts, msg_ts=msg_ts, created_at=now, updated_at=now, **extra)
        try:
            self.conn.execute("INSERT INTO tasks (%s) VALUES (%s)" % (
                ",".join(cols), ",".join("?" * len(cols))), list(cols.values()))
        except sqlite3.IntegrityError:
            return None  # the same Slack event came twice
        return tid

    # -- the machine of a task ---------------------------------------------
    @staticmethod
    def _at(where: str, by: str, why: str) -> Dict[str, Any]:
        return {"where_hint": where, "place_by": by, "place_why": why, "placed_at": db.now_iso(),
                "auto_placed": int(by not in ("given", "default"))}

    def pick_place(self, text: str, where: Optional[str] = None) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        """(place columns, laptop room) of a task that enters the queue. A `where` that is no machine means that
        nobody named one: the server when the text needs it (`tied`) or is about what lives there (`auto`, it may
        still overflow), else the laptop when it has room now, else the server.
        The room comes back only for the laptop: `_settle` (or the caller) checks its places after that."""
        if where in WHERE_VALUES:
            why = "Pedida para la laptop" if where == "laptop" else "Pedida para " + SERVER_LABEL
            return self._at(where, "given", why), None
        level = place.level((text or "").split("\n\nContexto:\n")[0])
        if level == "tied":
            return self._at("server", "tied", "Necesita " + SERVER_LABEL), None
        if level == "prefers":
            return self._at("server", "auto", HERE_BETTER), None
        if SET_WHERE in WHERE_VALUES:  # the owner's setting: no look at the laptop, and the task may still overflow
            why = "la laptop" if SET_WHERE == "laptop" else SERVER_LABEL
            return self._at(SET_WHERE, "default", "Por defecto, " + why), None
        return self._pick_laptop()

    def _look(self) -> Dict[str, Any]:
        """The room of the laptop. One look for a whole tick: a bus that hangs costs it one timeout, not one a task."""
        looks = self._looks
        if looks is None:
            return place.read_room(self.sh, self.bus_bin())
        if "room" not in looks:
            looks["room"] = place.read_room(self.sh, self.bus_bin())
        return looks["room"]

    def _pick_laptop(self) -> Tuple[Dict[str, Any], Optional[Dict[str, Any]]]:
        room = self._look()
        if not room["ok"]:
            return self._at("server", "auto", "En %s: %s" % (SERVER_LABEL, room["why"])), None
        return self._at("laptop", "auto", room["why"]), room

    @staticmethod
    def _asked(where: Optional[str]) -> Dict[str, Any]:
        """The place columns of a task that is not queued yet: only a named machine is kept."""
        return {"where_hint": where, "place_by": "given"} if where in WHERE_VALUES else {"where_hint": DEFAULT_WHERE}

    # Places of the laptop that one measure of its room does not show: tasks that Polar sent there and still wait,
    # and tasks that it claimed after the measure. Arguments: the task itself, the time of the measure.
    TAKEN = ("(SELECT COUNT(*) FROM tasks o WHERE o.kind='task' AND o.id<>? AND ("
             "(o.status='queued' AND o.auto_placed=1 AND o.where_hint='laptop')"
             " OR (o.status='running' AND o.host='laptop' AND o.started_at>=?)))")

    def _settle(self, tid: str, room: Optional[Dict[str, Any]]) -> None:
        """Send an automatic laptop task to the server when the laptop has no place left for it. One statement, so
        of several tasks in the same minute each one counts the others."""
        if room:
            self.conn.execute("UPDATE tasks SET where_hint='server', place_why=? WHERE id=? AND status='queued' AND "
                              + self.TAKEN + ">=?", (LAPTOP_FULL, tid, tid, room["at"], room["free"]))

    def _insert_queued(self, title: str, text: str, channel: str, thread_ts: Optional[str], msg_ts: Optional[str],
                       where: Optional[str] = None) -> Optional[str]:
        at, room = self.pick_place(text, where)
        tid = self._insert("task", "queued", title, text, channel, thread_ts, msg_ts, **at)
        if tid:
            self._settle(tid, room)
        return tid

    def _insert_new(self, title: str, text: str, channel: str, thread_ts: Optional[str], msg_ts: Optional[str],
                    where: Optional[str] = None) -> Optional[str]:
        """A new task: to triage, or to the queue when triage is off."""
        if not self.triage_on():
            return self._insert_queued(title, text, channel, thread_ts, msg_ts, where)
        return self._insert("task", "triage", title, text, channel, thread_ts, msg_ts, **self._asked(where))

    def _queue(self, t: Dict[str, Any], where: Optional[str] = None, **fields: Any) -> bool:
        """Put the task row `t` in the queue and choose its machine (`where`, else the one named when it was
        created, else pick_place). The look at the laptop can take seconds, so the row must still have the status
        that `t` shows: False when another process moved it."""
        if where is None and t.get("place_by") == "given":
            where = t["where_hint"]
        at, room = self.pick_place(t["text"], where)
        fields.update(at, status="queued", queue_notified=0, updated_at=db.now_iso())
        cur = self.conn.execute("UPDATE tasks SET %s WHERE id=? AND status=? AND route_done=0" % ", ".join(
            k + "=?" for k in fields), list(fields.values()) + [t["id"], t["status"]])
        if cur.rowcount != 1:
            return False
        self._settle(t["id"], room)
        return True

    @staticmethod
    def thread_refs(text: str, channel: str = "", own_thread: Optional[str] = None) -> List[str]:
        """Slack thread refs «<channel>:<ts>» in `text`: each permalink (a `thread_ts=` parameter wins over the
        message ts), then the thread of the message itself when it has one."""
        refs: List[str] = []
        for m in PERMALINK.finditer(text or ""):
            digits = m.group(2)
            tp = THREAD_TS_PARAM.search(m.group(3) or "")
            ref = "%s:%s" % (m.group(1), tp.group(1) if tp else "%s.%s" % (digits[:10], digits[10:]))
            if ref not in refs:
                refs.append(ref)
        if own_thread and channel:
            ref = "%s:%s" % (channel, own_thread)
            if ref not in refs:
                refs.append(ref)
        return refs[:4]

    def bus_json(self, *args: str, deadline: Optional[float] = None) -> Any:
        """`agent-bus <args>` as parsed JSON, or None on any failure or timeout. `deadline` is a monotonic time:
        the call gets what is left of it and does not start after it."""
        timeout = BUS_QUICK_TIMEOUT
        if deadline is not None:
            timeout = min(timeout, deadline - time.monotonic())
            if timeout <= 0.2:
                return None
        rc, out = self.sh([self.bus_bin(), *args], timeout)
        if rc != 0 or not (out or "").strip():
            return None
        try:
            return json.loads(out)
        except ValueError:
            return None

    def thread_owner(self, refs: List[str]) -> Optional[Tuple[str, str]]:
        """The first owner session of one of the thread refs that is live or parked: (session id, label).
        Closed owners, every bus failure and the OWNER_BUDGET deadline give None (normal triage)."""
        deadline = time.monotonic() + OWNER_BUDGET
        for ref in refs:
            owners = self.bus_json("owners", "thread", ref, deadline=deadline)
            if not isinstance(owners, list):
                continue
            for o in owners[:3]:
                sid = o if isinstance(o, str) else (o.get("session") or o.get("session_id") or o.get("id")
                                                    if isinstance(o, dict) else None)
                if not sid or not re.fullmatch(r"[\w-]{4,64}", str(sid)):
                    continue
                row = self.bus_json("session", str(sid), deadline=deadline)
                if isinstance(row, dict) and bus_state(row) in ("live", "parked"):
                    label = row.get("title") or row.get("tmux") or str(sid)[:8]
                    return str(sid), str(label)
        return None

    def create_task(self, channel: str, thread_ts: str, msg_ts: Optional[str], text: str,
                    where: Optional[str] = None, intake: bool = False,
                    own_thread: Optional[str] = None, context: str = "") -> Optional[str]:
        """A new task. `intake` is a task that the owner wrote (DM or web): a Slack thread in it that a live or
        parked session owns sends the task straight to that session (no triage). `context` (from Mando) is added to the
        task text as its own block; the thread scan and the status check read only `text`. No `where`: pick_place
        chooses the machine when the task enters the queue."""
        full = text + (("\n\nContexto:\n" + context.strip()) if (context or "").strip() else "")
        if intake and self.triage_on():
            try:
                found = self.thread_owner(self.thread_refs(text, channel, own_thread))
            except Exception:
                log.exception("thread owner lookup failed")
                found = None
            if found:
                return self._insert("task", "matched", clip_title(text), full, channel, thread_ts, msg_ts,
                                    match_session=found[0], match_label=found[1][:80], match_reason=OWNER_REASON,
                                    match_conf="high", area=self.area_of_session(found[0]), **self._asked(where))
        if intake and self.status_answer_on() and is_status_question(text):
            tid = self._insert("task", "answering", clip_title(text), full, channel, thread_ts, msg_ts,
                               **self._asked(where))
            if tid:
                self.spawn(lambda: self.answer_status(tid))
            return tid
        return self._insert_new(clip_title(text), full, channel, thread_ts, msg_ts, where)

    def _back_to_triage(self, tid: str) -> None:
        if self.triage_on():
            self.update(tid, status="triage", queue_notified=0)
        else:
            self._queue(self.get(tid))

    def answer_status(self, tid: str) -> bool:
        """Answer a status question with `status-answer` (no session). Exit 0: post the answer in the thread, store a
        silent report card with one follow-up «Pregúntale a la sesión», close the task. Exit 3, a timeout or any error:
        the task goes to normal triage and the owner reads nothing about it. Return True when answered."""
        t = self.get(tid)
        if not t or t["status"] != "answering":
            return False
        answer, sources = "", []
        try:
            rc, out = self.sh([self.status_bin(), "--json", "--", t["text"].split("\n\nContexto:\n")[0]], STATUS_TIMEOUT)
            if rc == 0:
                data = json.loads((out or "").strip().splitlines()[-1])
                if isinstance(data, dict) and data.get("ok") and str(data.get("answer_md") or "").strip():
                    answer = str(data["answer_md"]).strip()
                    sources = [str(x) for x in (data.get("sources") or [])][:12]
        except Exception as exc:
            log.warning("status-answer failed for task %s: %s", tid, type(exc).__name__)
        if not answer:
            self._back_to_triage(tid)
            return False
        cur = self.conn.execute(
            "UPDATE tasks SET status='done', finished_at=?, updated_at=? WHERE id=? AND status='answering'",
            (db.now_iso(), db.now_iso(), tid))  # closed before anything is posted: a crash cannot re-triage it
        if cur.rowcount != 1:
            return False
        try:
            body = answer + (("\n\nFuentes: " + ", ".join(sources)) if sources else "")
            db.create_request(self.conn, "report", "Estado: " + clip_title(t["text"])[:50], "Pregunta: " + t["text"][:250],
                              STATUS_REQUESTER, draft_text=body,
                              target_channel=t["channel"], target_thread_ts=t["thread_ts"] or None,
                              report={"next": [STATUS_FOLLOW_UP]})
        except Exception:
            log.exception("status card of task %s not stored", tid)
        if (os.environ.get("POLAR_DELIVERY") or "dm").strip().lower() == "web" and (t["thread_ts"] or self.notices_on()):
            # The web is the only channel for the card: the thread post is the Slack copy. A task with no thread
            # (Mando, quiet mode) posts nothing: the report card is the answer.
            self.say(t["channel"], t["thread_ts"], answer[:3500])  # In dm mode the card shows in the thread.
        self.status_line(tid, "✅ Te respondí con el estado actual, sin abrir una sesión. "
                              "Si falta algo, escribe aquí y lo paso a la sesión.")
        return True

    def approved_step(self, approved: str, sid: str) -> Dict[str, str]:
        """Checks `<card id>:<key>` for a handoff. The card is of the asking session (or of a session it continues)
        and not older than HANDOFF_APPROVAL_DAYS. Two cards count: a decision where the owner chose the option `key`,
        and a report where he started a follow-up (`next`, or `next2` for the second one of a press with several, in
        the order of `polar status` → steps). Each one opens one write step: `slot` is its key in result_json.
        Raises ValueError with the reason. Without this, the laptop session must ask again (2026-12-07: the owner
        approved a WhatsApp message on a card and had to approve it a second time; 2026-12-15: the same with a
        follow-up of a report)."""
        rid, _, key = (approved or "").partition(":")
        rid, key = rid.strip(), key.strip()
        if not rid or not key:
            raise ValueError("--approved needs <card id>:<option key>")
        if not sid:
            raise ValueError("--approved needs a session id in --requester")
        req = db.get(self.conn, rid)
        if not req:
            raise ValueError("card %s not found" % rid)
        res, slot = req.get("result") or {}, "handoff"
        if req.get("kind") == "decision":
            if req.get("status") != "chosen" or res.get("option") != key:
                raise ValueError("card %s: the owner did not choose «%s» (status %s, option %s)"
                                 % (rid, key, req.get("status"), res.get("option")))
            label = next((o.get("label") or key for o in (req.get("options") or []) if o.get("key") == key), key)
        elif req.get("kind") == "report":
            label, slot = self._started_step(req, key)
        else:
            raise ValueError("card %s is not a decision or a report" % rid)
        owner = ((req.get("requester") or "").split() or [""])[0]
        if not HANDOFF_SID.fullmatch(owner) or sid not in db.lineage(owner):
            raise ValueError("card %s belongs to another session" % rid)
        decided = req.get("decided_at") or ""
        limit = (datetime.now(timezone.utc) - timedelta(days=HANDOFF_APPROVAL_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        if decided < limit:
            raise ValueError("card %s was decided more than %d days ago" % (rid, HANDOFF_APPROVAL_DAYS))
        if res.get(slot):
            raise ValueError("card %s already opened handoff %s" % (rid, res[slot]))
        return {"id": rid, "title": req.get("title") or "", "label": label, "slot": slot, "kind": req["kind"],
                "note": str(res.get("respond_note") or "").strip()}

    @staticmethod
    def _started_step(req: Dict[str, Any], key: str) -> Tuple[str, str]:
        """(text, slot) of the follow-up `key` that the owner started on a report. Only his press counts (`via` =
        next, written by Polar.on_next): a follow-up that the report only suggests, «ok» or «Pedir cambios» do not."""
        rid, res, m = req["id"], req.get("result") or {}, HANDOFF_STEP_KEY.fullmatch(key)
        if not m:
            raise ValueError("report %s: --approved needs <report id>:next (or next1, next2, next3)" % rid)
        steps = res.get("steps") or []
        if req.get("status") != "revise" or res.get("via") != "next" or not steps:
            raise ValueError("report %s: the owner did not start a follow-up (status %s)" % (rid, req.get("status")))
        if not m.group(1) and len(steps) > 1:
            raise ValueError("report %s: the owner started %d follow-ups; name one, next1 to next%d"
                             % (rid, len(steps), len(steps)))
        n = int(m.group(1) or 1)
        if n > len(steps):
            raise ValueError("report %s: the owner started only %d follow-up(s)" % (rid, len(steps)))
        return steps[n - 1], "handoff_next%d" % n

    def create_handoff(self, title: str, text: str, requester: str, approved: str = "",
                       tier: Optional[str] = None) -> Optional[str]:
        """A server session hands one step to a new laptop session (browser, laptop-only MCP). Only the laptop
        claims it (where_hint laptop-only: launch_queued never starts it on the server). With `approved`
        (`<card id>:<option key>` or `<report id>:next`, checked by approved_step) the step may write what the text
        asks, once: the card keeps the task id in its slot of result_json, and a second handoff with the same
        approval is refused. A follow-up is one short line, so its approval covers only what that line says.
        `tier` (routine or build, None = not set) picks the start model of the laptop session, as in triage_set;
        any other value raises ValueError."""
        if tier is not None and tier not in TIERS:
            raise ValueError("--tier is one of " + ", ".join(TIERS))
        parts = (requester or "").split()
        sid = parts[0] if parts and HANDOFF_SID.fullmatch(parts[0]) else ""
        back = parts[1] if len(parts) > 1 else ""
        if approved:
            ok = self.approved_step(approved, sid)
        if approved and ok["kind"] == "report":
            rule = ("El dueño ya aprobó este paso: en el informe «%s» (%s) eligió el seguimiento «%s». %sHaz las "
                    "escrituras del texto que ese seguimiento pide, una sola vez, y no pidas otra aprobación para "
                    "ellas. La aprobación cubre solo lo que dice el seguimiento: si el texto pide dinero, datos de "
                    "producción o una credencial y el seguimiento no lo nombra, o pide cualquier otra escritura, "
                    "pídelo al dueño con polar ask. Un mensaje a otra persona siempre necesita una tarjeta con su "
                    "texto exacto. Guarda una captura de lo que hiciste. "
                    % (ok["title"], ok["id"], ok["label"],
                       "Su nota, que manda sobre el texto: «%s». " % ok["note"] if ok["note"] else ""))
        elif approved:
            rule = ("El dueño ya aprobó este paso en la tarjeta «%s» (%s), opción «%s». Haz las escrituras que pide "
                    "el texto (un mensaje, un formulario, un cambio), tal como están escritas y una sola vez; no "
                    "pidas otra aprobación. Cualquier otra escritura, o un texto distinto del aprobado, pídelo al "
                    "dueño con polar ask. Guarda una captura de lo que hiciste. "
                    % (ok["title"], ok["id"], ok["label"]))
        else:
            rule = ("Haz solo lecturas y revisiones (navegador, MCP de la laptop). No mandes mensajes, no envíes "
                    "formularios y no cambies datos; si hace falta, pídelo al dueño con polar ask. ")
        body = "[Paso delegado por una sesión del servidor%s] %s\n\n%s" % (
            " (" + back + ")" if back else "", text.strip(), rule)
        if sid:
            # By session id, not by tmux name: agent-bus resumes a parked or closed session under a new name
            # (task-w<sid8>), and it follows a handoff successor. The tmux name is only a hint (--place).
            ref = "handoff:" + uuid.uuid4().hex[:12]
            body += ("Al terminar, manda el resultado (máx. 15 líneas) a esa sesión por su id (le llega aunque "
                     "la sesión cambió de nombre, se estacionó o se cerró):\n"
                     "~/.local/bin/agent-bus deliver " + sid + " --ref " + ref + " --from handoff"
                     + (" --place " + back if back else "") + " --text-file - <<'RESULTADO'\n"
                     "<resultado>\nRESULTADO\n"
                     "Revisa que la salida diga «delivered», «queued» o «met»; luego termina con /exit.")
        elif back.startswith(("task-", "release-desk")):
            body += ("Al terminar, manda el resultado (máx. 15 líneas) a esa sesión: "
                     "printf '%s' '<resultado>' | ~/.local/bin/herdr-deliver --tmux " + back + " - ; "
                     "luego termina con /exit.")
        if approved:
            # Claim the approval before the task exists: of two handoffs with the same one, only one gets a task.
            slot = "$." + ok["slot"]
            claim = "pending-" + uuid.uuid4().hex[:8]
            got = self.conn.execute(
                "UPDATE requests SET result_json=json_set(COALESCE(result_json,'{}'),?,?) WHERE id=?"
                " AND json_extract(COALESCE(result_json,'{}'),?) IS NULL", (slot, claim, ok["id"], slot))
            if got.rowcount != 1:
                raise ValueError("card %s already opened a handoff" % ok["id"])
        tid = self._insert("task", "queued", clip_title(title or text), body, OWNER_DM, "", None,
                           where_hint="laptop-only", place_by="given", place_why="Pedida para la laptop", requester=requester or None,
                           area=self.area_of_session(sid), tier=tier)  # the helper works in the folder of the asker
        if approved:
            if tid:
                self.conn.execute("UPDATE requests SET result_json=json_set(result_json,?,?) WHERE id=?",
                                  (slot, tid, ok["id"]))
            else:  # no task was created: the approval is not used
                self.conn.execute("UPDATE requests SET result_json=json_remove(result_json,?) WHERE id=?",
                                  (slot, ok["id"]))
        return tid

    def check_leader(self, sid: str) -> None:
        """Raise ValueError unless the bus says that `sid` holds the leader lane. Fails closed: no bus, no
        `lane` command, a timeout or odd output refuse too, with the cause in the message."""
        cause = ""
        if not sid:
            cause = "no sé qué sesión llama"
        else:
            rc, out = self.sh([self.bus_bin(), "lane", "who", LEADER_LANE, "--json"], LEADER_LANE_TIMEOUT)
            if rc is None:
                cause = "agent-bus no respondió o no está instalado"
            elif rc == 3:
                cause = "nadie tiene el carril"
            elif rc != 0:
                cause = "agent-bus lane who salió con código %d" % rc
            else:
                try:
                    holder = json.loads(out)["holder"]
                except (ValueError, TypeError, KeyError, RecursionError):
                    cause = "respuesta de agent-bus ilegible"
                else:
                    if isinstance(holder, str) and holder.lower() == sid:
                        return
                    cause = "el carril es de otra sesión" if holder else "nadie tiene el carril"
        raise ValueError("solo la sesión líder abre tareas (carril «%s»). Para un paso en la laptop usa polar "
                         "handoff; para trabajo de una iniciativa agrega un punto con agent-bus initiative item "
                         "add. (%s)" % (LEADER_LANE, cause))

    def leader_open(self, machine: str) -> int:
        """How many tasks of the leader wait or run on `machine` (server or laptop). A running task counts where it
        runs (`host`), a queued one where it goes (`where_hint`): the two can differ after an overflow or a grace.
        «parked» stays for ever and uses no slot, and neither does a task that sent its result (leader_results):
        its session may stay open or do more, and the total limit of sessions and the memory limit still count it."""
        return self.conn.execute(
            "SELECT COUNT(*) AS n FROM tasks WHERE kind='task' AND msg_ts LIKE ? AND delivered_at IS NULL AND"
            " CASE status WHEN 'running' THEN CASE host WHEN 'laptop' THEN 'laptop' ELSE 'server' END"
            " WHEN 'queued' THEN CASE where_hint WHEN 'server' THEN 'server' ELSE 'laptop' END END = ?",
            (LEADER_MARK + "%", machine)).fetchone()["n"]

    def leader_results(self, force: bool = False) -> int:
        """Mark the open tasks of the leader whose result the bus has: a message with ref `task:<mark>` that is not
        for the task's own session. Sent is enough (queued too): the session did its part. It never closes a
        session. At most one bus call each FOLLOW_BUS_EVERY (`force` skips the gate) and none when no task is open.
        A bus failure changes nothing. Returns how many it marked."""
        now = time.monotonic()
        if not force and self._results_at is not None and now - self._results_at < FOLLOW_BUS_EVERY:
            return 0
        self._results_at = now
        todo = {"task:" + t["msg_ts"][len(LEADER_MARK):]: t for t in self.rows("task", "queued", "running")
                if str(t.get("msg_ts") or "").startswith(LEADER_MARK) and not t.get("delivered_at")}
        if not todo:
            return 0
        rc, out = self.sh([self.bus_bin(), "deliveries", "--json", "--max", str(LEADER_RESULT_ROWS)], BUS_QUICK_TIMEOUT)
        try:
            rows = json.loads(out) if rc == 0 else []
        except ValueError:
            rows = []
        n = 0
        for r in rows if isinstance(rows, list) else []:
            t = todo.get(str(r.get("ref") or "")) if isinstance(r, dict) else None
            if not t or r.get("session_id") == t.get("session_id") or str(r.get("outcome") or "").startswith("cancel"):
                continue
            # not `update`: updated_at says when the task last moved, and follow_bus waits after a move
            n += self.conn.execute("UPDATE tasks SET delivered_at=? WHERE id=? AND delivered_at IS NULL",
                                   (r.get("created_at") or db.now_iso(), t["id"])).rowcount
        return n

    def create_leader_task(self, title: str, text: str, caller: str, requester: str = "", where: Optional[str] = None,
                           tier: Optional[str] = None, area: Optional[str] = None,
                           effort: Optional[str] = None) -> Optional[str]:
        """A normal queued task (no triage, no notice when it is created) that the leader session opens for the
        owner. `caller` is the session that runs the command, as the CLI found it (never the --requester text):
        only the holder of the bus lane may open one, within a limit for each machine (leader_open). `where` is as in triage_set:
        server, or laptop (the laptop claims it first, the server takes it after the grace). None: pick_place
        chooses, and a laptop at its limit gives way to the server.
        `effort`: the reasoning effort of the session (EFFORTS); None = the default of the tier (TIER_EFFORT).
        Raises ValueError with the reason."""
        caller = (caller or "").strip().lower()
        sid = caller if HANDOFF_SID.fullmatch(caller) else ""
        parts = (requester or "").split()
        if parts and parts[0].lower() != caller:
            raise ValueError("--requester nombra otra sesión: la sesión que llama se identifica sola.")
        if where is not None and where not in WHERE_VALUES:
            raise ValueError("--where es server o laptop")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("--effort es " + ", ".join(EFFORTS))
        back = parts[1] if len(parts) > 1 else ""
        self.check_leader(sid)
        mark = uuid.uuid4().hex[:12]
        # One line, and first: the laptop launcher joins the lines of a task text and cuts it at 3,000 characters.
        body = ("[Tarea abierta por el líder (sesión %s) a petición del dueño. Al terminar, escribe el resultado "
                "(máx. 15 líneas) en un archivo y mándalo al líder: ~/.local/bin/agent-bus deliver %s --ref task:%s "
                "--from task%s --text-file <archivo> . Código de salida 0 = el bus lo tiene (le llega aunque el "
                "líder esté estacionado o cerrado); otro código = dilo en tu informe. Luego termina con tu polar "
                "report de siempre.]\n\n%s"
                % (sid[:8], sid, mark, " --place " + shlex.quote(back) if back else "", text.strip()))
        at, room = self.pick_place((title or "") + "\n" + text, where)  # not `body`: its first line is ours
        if any(self.leader_open(m) >= LEADER_OPEN_MAX for m in {at["where_hint"], "server" if room else at["where_hint"]}):
            self.leader_results(force=True)  # a result of this minute frees its place now
        if at["place_why"] == HERE_BETTER and self.leader_open("server") >= LEADER_OPEN_MAX:
            at, room = self._pick_laptop()  # the server is only the better place: a laptop with room beats a refusal
        self.conn.execute("BEGIN IMMEDIATE")  # two calls at once must not both pass the limit
        try:
            if room and self.leader_open("laptop") >= LEADER_OPEN_MAX:
                at = self._at("server", "auto", "En %s: la laptop ya tiene %d tareas del líder" % (SERVER_LABEL, LEADER_OPEN_MAX))
            elif room and self.conn.execute("SELECT " + self.TAKEN + " AS n",
                                            ("", room["at"])).fetchone()["n"] >= room["free"]:
                at = self._at("server", "auto", LAPTOP_FULL)
            where = at["where_hint"]
            opened = self.leader_open(where)
            if opened >= LEADER_OPEN_MAX:
                raise ValueError("límite de tareas del líder en cola o corriendo en %s: %d de %d; dile al dueño "
                                 "antes de abrir más.%s" % (
                                     "la laptop" if where == "laptop" else SERVER_LABEL, opened, LEADER_OPEN_MAX,
                                     "" if at["place_by"] == "given" else " (%s.)" % at["place_why"]))
            tid = self._insert("task", "queued", clip_title(title or text), body, OWNER_DM, "", LEADER_MARK + mark,
                               requester=" ".join([sid] + parts[1:]),  # the id as the bus has it
                               area=area or self.area_of_session(sid), tier=tier, effort=effort, **at)
        except BaseException:
            try:
                self.conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass  # SQLite already rolled it back (disk full): keep the first error
            raise
        self.conn.execute("COMMIT")
        return tid

    def tell_leader(self, t: Dict[str, Any], why: str) -> None:
        """A task of the leader did not start: tell the leader, which waits for a result that will not come.
        Best effort; the owner still gets the notice of the failed start."""
        if not str(t.get("msg_ts") or "").startswith(LEADER_MARK):
            return
        parts = str(t.get("requester") or "").split()
        if not (parts and HANDOFF_SID.fullmatch(parts[0])):
            return
        argv = [self.bus_bin(), "deliver", parts[0], "--from", "task", "--ref", "task-failed:" + str(t["id"]),
                "--text", "Polar: la tarea %s «%s» que abriste no arrancó (%s). No va a mandar resultado."
                % (t["id"], t.get("title") or "", why)]

        def go() -> None:
            try:
                self.sh(argv, BUS_TIMEOUT)
            except Exception as e:  # best effort
                log.warning("tell_leader %s: %s", t.get("id"), type(e).__name__)

        self.spawn(go)  # `deliver` may wake a session and take minutes: never inside the daemon's tick

    def create_agent_task(self, channel: str, thread_ts: str, text: str,
                          where: Optional[str] = None, msg_ts: Optional[str] = None) -> Optional[str]:
        """An «Abro un agente» card, owner chose yes. The router already found no owner: skip triage.
        `msg_ts` is needed when there is no thread (quiet mode): it keeps the task unique.
        `where`: server, laptop, or anything else (the card says `auto`) for a machine that Polar chooses."""
        return self._insert_queued(clip_title(text), text, channel, thread_ts, msg_ts or thread_ts, where)

    def create_steer(self, channel: str, thread_ts: Optional[str], msg_ts: Optional[str], text: str,
                     **target: Any) -> Optional[str]:
        return self._insert("steer", "new", clip_title(text), text, channel, thread_ts, msg_ts, **target)

    def orphan_card(self, req: Dict[str, Any], text: str, msg_ts: Optional[str] = None) -> Optional[str]:
        """The owner wrote `text` for a card that names no session (a script, the router, an old card). No session
        would get it, so it starts a task in the card's thread. An «Abrir agente» card starts its agent with the
        text. Any other card goes to triage, which finds the session that owns the subject or opens a new one.
        Return the task id, or None when the card or the message already has its task."""
        channel, thread = req.get("dm_channel") or OWNER_DM, req.get("dm_ts") or ""
        text = text.strip()
        agent_ts = None
        if not thread:
            if self.notices_on():
                # A silent report has no DM and so no thread: the notice that starts the task is the thread root.
                thread = self.say(channel, None, self.orphan_said(req))
                if not thread:
                    return None
            else:
                agent_ts = "card:" + req["id"]  # quiet mode: no notice, so the task has no thread
        if req.get("agent_where"):
            brief = req.get("draft_text") or req["title"]
            return self.create_agent_task(channel, thread, "%s\n\nInstrucción del dueño al abrir el agente: %s" % (
                brief, text), req["agent_where"], msg_ts=agent_ts)
        said = "\n".join(x.strip() for x in (req.get("context"), req.get("draft_text")) if x and x.strip())
        who = (req.get("requester") or "").strip()
        body = ("Sobre la tarjeta «%s»: %s\n\n"
                "[Tarjeta de Polar %s (%s) sin sesión%s. El dueño escribió esto en ella y nadie lo recibió. "
                "Si una sesión ya lleva este tema, es de ella. Lee `polar status %s`; si haces una tarjeta nueva "
                "en su lugar, usa --replaces %s.]" % (
                    req["title"], text, req["id"], req["kind"],
                    ", hecha por «%s»" % who if who else "", req["id"], req["id"]))
        if said:
            body += "\n\nLa tarjeta decía:\n" + said[:MAX_CARD_QUOTE]
        first = self.original_request(who)
        if first:  # a follow-up click carries only the step text: the new session also needs the real question
            body += "\n\nLa petición original del dueño (tarea %s):\n%s" % (first[0], first[1][:MAX_CARD_QUOTE])
        return self._insert_new(clip_title(body), body, channel, thread, msg_ts or "card:" + req["id"])

    def original_request(self, requester: str) -> Optional[Tuple[str, str]]:
        """(task id, text) of the owner task behind a requester (see db.task_of_requester), or None."""
        row = db.task_of_requester(self.conn, requester)
        return (row["id"], row["text"]) if row and (row["text"] or "").strip() else None

    def orphan_said(self, req: Dict[str, Any]) -> str:
        """What the owner reads in the card's thread when his text started a task."""
        if req.get("agent_where"):
            return "🤖 Esta tarjeta no tenía sesión: abro el agente con tu instrucción."
        return self.received("🧭 Esta tarjeta no tenía sesión: tu texto abre una tarea.")

    def received(self, head: str) -> str:
        return head + (" Reviso si ya hay una sesión para esto…" if self.triage_on() else " Abro una sesión…")

    def attach(self, found: List[Dict[str, Any]], key: str) -> Tuple[str, str]:
        """Download the files of a message. Return (note for the session, words for the owner's notice)."""
        if not found:
            return "", ""
        try:
            rows = files.save(found, key, self.fetch)
        except Exception as exc:  # a full disk, a bad folder: the message must still reach a session
            log.error("files of %s not saved: %s", key, type(exc).__name__)
            n = len(found)
            return ("Archivos adjuntos que no pude bajar (%d): error al guardarlos en %s." % (n, SERVER_LABEL),
                    " (⚠️ no pude bajar %d)" % n)
        ok = len([r for r in rows if r.get("path")])
        bad = len(rows) - ok
        seen = []
        if ok:
            seen.append("📎 %d archivo%s" % (ok, "" if ok == 1 else "s"))
        if bad:
            seen.append("⚠️ no pude bajar %d" % bad)
        return files.describe(rows, key), " (" + ", ".join(seen) + ")"

    # -- Slack events ------------------------------------------------------
    def on_message(self, ev: Dict[str, Any]) -> None:
        """One `message` event from the owner's DM with Polar. Ignore anything else."""
        if ev.get("subtype") not in OK_SUBTYPES or ev.get("bot_id") or ev.get("user") != self.owner_id:
            return
        if ev.get("channel_type") not in (None, "im"):
            return
        text = (ev.get("text") or "").strip()
        shared = forwarded_text(ev)
        if shared:
            text = (text + "\n\n" if text else "Encárgate de este mensaje reenviado.\n\n") + shared
        found = files.message_files(ev)
        channel, ts, thread = ev.get("channel"), ev.get("ts"), ev.get("thread_ts")
        if not (text or found) or not channel or not ts:
            return
        if self.conn.execute("SELECT 1 FROM tasks WHERE msg_ts=?", (ts,)).fetchone() or \
                self.conn.execute("SELECT 1 FROM picks WHERE source_ts=?", (ts,)).fetchone():
            return
        if files.has_audio(found) and not ARROW.match(text) and not (thread and thread != ts):
            if ts not in self._audio_busy:  # transcription takes minutes: not in the Slack handler
                self._audio_busy.add(ts)
                self.spawn(lambda: self._audio_message(channel, ts, thread, text, found))
            return
        note, seen = self.attach(found, ts)
        m = ARROW.match(text)
        if m:
            rest = m.group(2).strip()
            if rest or note:
                self.create_steer(channel, thread or ts, ts, with_note(rest, note), target_tab=int(m.group(1)))
            return
        if thread and thread != ts:
            self._steer_thread(channel, thread, ts, with_note(text, note))
            return
        items = [] if note else split_items(text)  # a message with files is one task, never a pick list
        if items:
            self._post_pick(channel, ts, items)
            return
        tid = self.create_task(channel, ts, ts, with_note(text, note), intake=True, own_thread=thread)
        if tid:
            self.status_line(tid, self.received("🧭 Recibido%s." % seen))

    def _caption(self, f: Dict[str, Any]) -> Optional[str]:
        from polar.inbox import transcript_of
        from polar.tokens import get_token
        return transcript_of(f, get_token("user") or "")

    def _topics(self, transcript: str) -> List[Dict[str, str]]:
        """Split a transcript into topics with a small model. [] when it cannot."""
        claude = self.claude_bin()
        if not claude:
            return []
        try:
            rc, out = self.sh([claude, "-p", "--model", "haiku", "--output-format", "json",
                               TOPIC_PROMPT + transcript[:30000]], TOPIC_TIMEOUT)
        except Exception:
            return []
        return parse_topics(out) if rc == 0 else []

    def _audio_message(self, channel: str, ts: str, thread: Optional[str], text: str,
                       found: List[Dict[str, Any]]) -> None:
        """A top-level message with a voice note or video: transcribe, split into topics, then one task or a
        pick list. Runs in a thread. Any failure falls back to a normal file task."""
        try:
            rows: List[Dict[str, Any]] = []
            try:
                rows = files.save(found, ts, self.fetch)
                files.add_transcripts(rows, found, self._caption)
                note = files.describe(rows, ts)
                ok = len([r for r in rows if r.get("path")])
                seen = ["📎 %d archivo%s" % (ok, "" if ok == 1 else "s")] if ok else []
                if len(rows) > ok:
                    seen.append("⚠️ no pude bajar %d" % (len(rows) - ok))
                seen_s = " (" + ", ".join(seen) + ")" if seen else ""
            except Exception as exc:
                log.error("audio files of %s not saved: %s", ts, type(exc).__name__)
                rows, (note, seen_s) = [], self.attach(found, ts)
            transcript = "\n\n".join(r["transcript"] for r in rows if r.get("transcript"))
            topics = self._topics(transcript) if transcript else []
            if len(topics) >= AUDIO_MIN_ITEMS:
                tail = "\n\n(Mensaje original: %s)" % text if text else ""
                tail += "\n\nNota de voz completa y su transcripción: `polar files %s`." % ts
                self._post_pick(channel, ts, [t["title"] + "\n" + t["text"] + tail for t in topics])
                return
            head = text or (topics[0]["title"] if topics else ONLY_FILES)
            tid = self.create_task(channel, ts, ts, head + "\n\n" + note, intake=True, own_thread=thread)
            if tid:
                self.status_line(tid, self.received("🧭 Recibido%s." % seen_s))
        except Exception:
            log.exception("voice note %s failed", ts)
        finally:
            self._audio_busy.discard(ts)

    def _caught(self, key: str, now: float) -> float:
        """The time up to which a catch-up round already read the DM. First run: one hour back."""
        try:
            return float(db.get_meta(self.conn, key))
        except (TypeError, ValueError):
            return now - 3600

    def _count_taken(self) -> int:
        return self.conn.execute(
            "SELECT (SELECT count(*) FROM tasks) + (SELECT count(*) FROM picks)").fetchone()[0]

    def _catch_up_take(self, m: Dict[str, Any], oldest: float, latest: float, parent: Optional[str] = None) -> bool:
        """Give one missed message to the intake. True when it made a task, a steer or a pick."""
        ts = m.get("ts")
        try:
            t = float(ts)
        except (TypeError, ValueError):
            return False
        if m.get("user") != self.owner_id or m.get("bot_id") or not (oldest < t <= latest) or ts == parent:
            return False
        ev = dict(m, channel=OWNER_DM, channel_type="im")
        if ev.get("files") and not ev.get("subtype"):
            ev["subtype"] = "file_share"  # history leaves the subtype out
        before = self._count_taken()
        self.intake(ev)
        if self._count_taken() > before:
            log.info("catch-up took %s", ts)
            return True
        return False

    def _catch_up_threads(self) -> List[str]:
        found: List[Tuple[str, str]] = []
        for r in self.conn.execute(
                "SELECT dm_ts, created_at FROM requests WHERE status IN ('shown','noted') AND dm_ts IS NOT NULL"
                " AND dm_ts != ''").fetchall():
            found.append((r["created_at"] or "", r["dm_ts"]))
        # «routed» and «parked» stay for ever: read only the threads of tasks that moved in the last 2 days.
        recent = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - CATCHUP_TASK_DAYS * 86400))
        for r in self.conn.execute(
                "SELECT thread_ts, created_at FROM tasks WHERE kind='task' AND thread_ts IS NOT NULL"
                " AND thread_ts != '' AND updated_at >= ? AND status IN (%s)" % ",".join("?" * len(OPEN_TASK_STATUSES)),
                (recent,) + OPEN_TASK_STATUSES).fetchall():
            found.append((r["created_at"] or "", r["thread_ts"]))
        out: List[str] = []
        for _, ts in sorted(found, key=lambda x: x[0], reverse=True):
            if ts not in out:
                out.append(ts)
        return out[:CATCHUP_MAX_THREADS]

    def catch_up(self, now: Optional[float] = None, threads: bool = True) -> int:
        """Read the owner's DM again for messages that no live event brought (Polar was down, or the connection
        dropped). Return how many made a task, a steer or a pick. A message Polar already took changes nothing.

        Two marks say how far a round already read: `dm_caught` (top level) and `dm_caught_threads`. Only a round
        that ended with no error moves its mark. A live event never moves them: a message that came live says
        nothing about an older one that was lost."""
        now = time.time() if now is None else now
        latest = now - CATCHUP_SETTLE
        taken = 0
        try:
            # At most one day back: after a long stop, old messages must not start as new tasks.
            oldest = max(self._caught("dm_caught", now), now - CATCHUP_MAX_AGE)
            msgs: List[Dict[str, Any]] = []
            cursor = None
            for _ in range(CATCHUP_PAGES):
                kw: Dict[str, Any] = dict(channel=OWNER_DM, oldest="%.6f" % oldest, limit=200)
                if cursor:
                    kw["cursor"] = cursor
                resp = self.bot.conversations_history(**kw)
                msgs += resp.get("messages") or []
                cursor = (resp.get("response_metadata") or {}).get("next_cursor")
                if not cursor:
                    break
            for m in sorted(msgs, key=lambda x: float(x.get("ts") or 0)):
                taken += self._catch_up_take(m, oldest, latest)
            if cursor and msgs:
                # More pages than we read (Slack gives the newest first): the older part is still unread, so
                # the mark stays at the oldest message of this round. The next round reads on from there.
                reached = min(float(m.get("ts") or 0) for m in msgs)
                db.set_meta(self.conn, "dm_caught", "%.6f" % max(oldest, min(reached, latest)))
            else:
                db.set_meta(self.conn, "dm_caught", "%.6f" % max(oldest, latest))
            if threads:
                oldest = max(self._caught("dm_caught_threads", now), now - CATCHUP_MAX_AGE)
                for parent in self._catch_up_threads():
                    try:
                        resp = self.bot.conversations_replies(channel=OWNER_DM, ts=parent,
                                                              oldest="%.6f" % oldest, limit=50)
                    except Exception as exc:
                        code = _code(exc)
                        if code == "ratelimited":
                            raise  # stop the round; the mark stays, so the next round reads all threads again
                        # One bad thread (its card message was deleted) must not stop the others.
                        log.warning("catch-up skipped thread %s: %s", parent, code)
                        continue
                    for m in sorted(resp.get("messages") or [], key=lambda x: float(x.get("ts") or 0)):
                        taken += self._catch_up_take(m, oldest, latest, parent)
                db.set_meta(self.conn, "dm_caught_threads", "%.6f" % max(oldest, latest))
        except Exception as exc:
            log.warning("catch-up stopped: %s", _code(exc))
        return taken

    def catch_up_due(self, now: Optional[float] = None) -> None:
        """Run catch_up on the first tick, then top level every 300 s and with threads every 900 s."""
        now = time.time() if now is None else now
        if self._catchup_at is None or self._catchup_threads_at is None \
                or now - self._catchup_threads_at >= CATCHUP_THREADS_EVERY:
            self._catchup_at = self._catchup_threads_at = now
            self.catch_up(now=now, threads=True)
        elif now - self._catchup_at >= CATCHUP_EVERY:
            self._catchup_at = now
            self.catch_up(now=now, threads=False)

    def replay(self, ts: str, channel: str = OWNER_DM) -> bool:
        """Read one DM of the owner again (Polar was down, or an old version dropped it). True when it made a
        task, a steer or a pick. A message that Polar already took changes nothing."""
        resp = self.bot.conversations_history(channel=channel, latest=ts, oldest=ts, inclusive=True, limit=1)
        found = [m for m in resp.get("messages") or [] if m.get("ts") == ts]
        if not found:
            return False
        ev = dict(found[0], channel=channel, channel_type="im")
        if ev.get("files") and not ev.get("subtype"):
            ev["subtype"] = "file_share"  # history leaves the subtype out
        before = self.conn.execute("SELECT (SELECT count(*) FROM tasks) + (SELECT count(*) FROM picks)").fetchone()[0]
        self.on_message(ev)
        after = self.conn.execute("SELECT (SELECT count(*) FROM tasks) + (SELECT count(*) FROM picks)").fetchone()[0]
        return after > before

    def on_mention(self, ev: Dict[str, Any]) -> None:
        """The owner tags @Polar in a channel or thread: the task opens in the owner's DM, with the thread link."""
        if ev.get("bot_id") or ev.get("user") != self.owner_id:
            return
        channel, ts = ev.get("channel"), ev.get("ts")
        if not channel or not ts:
            return
        if self.conn.execute("SELECT 1 FROM tasks WHERE msg_ts=?", (ts,)).fetchone():
            return
        root = ev.get("thread_ts") or ts
        ask = re.sub(r"<@[A-Z0-9]+>", "", ev.get("text") or "").strip() or "Encárgate de este hilo."
        link = blocks.SLACK_URL + "/archives/%s/p%s" % (channel, ts.replace(".", ""))
        if root != ts:
            link += "?thread_ts=%s&cid=%s" % (root, channel)
        text = ("%s\n\nHilo donde me etiquetaste: %s (canal %s, hilo %s). Léelo con "
                "`%s thread %s %s`; si un mensaje del hilo trae `files`, baja cada uno con "
                "`polar files <id del archivo>`." % (ask, link, channel, root, POLAR_BIN, channel, root))
        note, _ = self.attach(files.message_files(ev), ts)
        if note:
            text += "\n\n" + note
        head = ""  # quiet mode: no head, no thread; the text holds the link to the message
        if self.notices_on():
            head = self.say(OWNER_DM, None, "🧭 Me etiquetaste: %s\n%s" % (clip_title(ask), link))
            if not head:
                return
        tid = self.create_task(OWNER_DM, head, ts, text)
        if tid:
            self.status_line(tid, self.received("🧭 Recibido."))

    def _steer_thread(self, channel: str, thread: str, ts: str, text: str) -> None:
        task = self.conn.execute(
            "SELECT id FROM tasks WHERE kind='task' AND thread_ts=? ORDER BY created_at DESC, rowid DESC",
            (thread,)).fetchone()
        if task:
            self.create_steer(channel, thread, ts, text, target_task=task["id"])
            return
        req = self.conn.execute("SELECT * FROM requests WHERE dm_ts=?", (thread,)).fetchone()
        who = (req["requester"] if req else "") or ""
        if not card_has_reader(dict(req) if req else None):
            if not req or reads_own_cards(dict(req)):
                return  # not a card thread, or the card's script reads it
            # No session would read it: the message starts a task (or the card's agent) in this thread.
            req = dict(req)
            if self.orphan_card(req, text, msg_ts=ts) and self.notices_on():
                self.say(channel, thread, self.orphan_said(req))
            return
        who = real_requester(who)  # a prod-op card: the session after the op id
        sid = who.split()[0]
        owner = self.conn.execute(
            "SELECT id FROM tasks WHERE kind='task' AND session_id=?", (sid,)).fetchone()
        if owner:  # the card came from a server task: type into its tmux session
            self.create_steer(channel, thread, ts, text, target_task=owner["id"])
        else:
            self.create_steer(channel, thread, ts, text, requester=who)

    # -- pick card ---------------------------------------------------------
    def _post_pick(self, channel: str, ts: str, items: List[str]) -> None:
        pid = uuid.uuid4().hex[:8]
        try:
            self.conn.execute(
                "INSERT INTO picks (id, channel, source_ts, items_json, status, created_at)"
                " VALUES (?,?,?,?,?,?)",
                (pid, channel, ts, json.dumps(items, ensure_ascii=False), "planning", db.now_iso()))
        except sqlite3.IntegrityError:
            return
        note = self.say(channel, ts, "🧭 Recibí %d tareas. Las ordeno con lo que ya estamos haciendo…" % len(items))
        if note:
            self.conn.execute("UPDATE picks SET card_ts=? WHERE id=?", (note, pid))

    def get_pick(self, pid: str) -> Optional[Dict[str, Any]]:
        r = self.conn.execute("SELECT * FROM picks WHERE id=?", (pid,)).fetchone()
        if not r:
            return None
        d = dict(r)
        d["items"] = json.loads(d["items_json"])
        d["plan"] = json.loads(d["plan_json"]) if d.get("plan_json") else None
        return d

    def planning_picks(self) -> List[Dict[str, Any]]:
        return [{"id": p["id"], "items": json.loads(p["items_json"]), "created_at": p["created_at"],
                 "source_ts": p["source_ts"]}
                for p in self.conn.execute(
                    "SELECT * FROM picks WHERE status='planning' ORDER BY created_at, rowid").fetchall()]

    def plan_set(self, pid: str, raw: Any) -> Dict[str, Any]:
        """Store the plan of a pick. Raise ValueError with a clear message when it is not valid."""
        pick = self.get_pick(pid)
        if not pick:
            raise ValueError("unknown pick %s" % pid)
        if pick["status"] not in ("planning", "open", "plan_ready"):
            raise ValueError("pick %s has status %s; only planning or open accept a plan" % (pid, pick["status"]))
        plan = validate_plan(raw, len(pick["items"]))
        self.conn.execute(
            "UPDATE picks SET plan_json=?, status='plan_ready', old_status=CASE WHEN status='plan_ready'"
            " THEN old_status ELSE status END WHERE id=?",
            (json.dumps(plan, ensure_ascii=False), pid))
        return plan

    def process_plans(self) -> None:
        """Post the planned card for each pick whose plan arrived."""
        for r in self.conn.execute("SELECT id FROM picks WHERE status='plan_ready' ORDER BY created_at").fetchall():
            pick = self.get_pick(r["id"])
            text = "🧭 Ordené tus %d tareas. ¿Cuáles arranco?" % len(pick["items"])
            bl = blocks.plan_blocks(pick)
            if pick["old_status"] == "open":  # an old plain card exists: keep it, post the plan below it
                card = self.say(pick["channel"], pick["source_ts"], text, bl)
                if not card:
                    continue
                self._edit(pick["channel"], pick["card_ts"], "Tareas",
                           [{"type": "section", "text": {"type": "mrkdwn", "text":
                             "🧭 Encontré %d tareas. _Reemplazada por el plan de abajo._" % len(pick["items"])}}])
                self.conn.execute("UPDATE picks SET status='planned', old_card_ts=card_ts, card_ts=? WHERE id=?",
                                  (card, pick["id"]))
            else:
                if not (pick["card_ts"] and self._edit(pick["channel"], pick["card_ts"], text, bl)):
                    card = self.say(pick["channel"], pick["source_ts"], text, bl)
                    if not card:
                        continue
                    self.conn.execute("UPDATE picks SET card_ts=? WHERE id=?", (card, pick["id"]))
                self.conn.execute("UPDATE picks SET status='planned' WHERE id=?", (pick["id"],))

    def _edit(self, channel: str, ts: Optional[str], text: str, bl: List[Dict[str, Any]]) -> bool:
        if not ts:
            return False
        try:
            self.bot.chat_update(channel=channel, ts=ts, text=text, blocks=bl)
            return True
        except Exception as exc:
            log.error("pick card update failed: %s", _code(exc))
            return False

    def expire_plans(self) -> None:
        """No plan in time: show the plain list."""
        now = time.time()
        for r in self.conn.execute("SELECT id FROM picks WHERE status='planning'").fetchall():
            pick = self.get_pick(r["id"])
            if now - _epoch(pick["created_at"]) < self.plan_timeout():
                continue
            if not self.conn.execute("UPDATE picks SET status='open' WHERE id=? AND status='planning'",
                                     (pick["id"],)).rowcount:
                continue
            text = "🧭 Encontré %d tareas. ¿Cuáles arranco?" % len(pick["items"])
            bl = blocks.pick_blocks(pick, intro="No llegó el plan; aquí está la lista tal cual.")
            if not self._edit(pick["channel"], pick["card_ts"], text, bl):
                card = self.say(pick["channel"], pick["source_ts"], text, bl)
                if card:
                    self.conn.execute("UPDATE picks SET card_ts=? WHERE id=?", (card, pick["id"]))

    def post_original(self, pid: str) -> bool:
        pick = self.get_pick(pid)
        if not pick:
            return False
        lines = ["%d. %s" % (i + 1, " ".join(t.split())) for i, t in enumerate(pick["items"])]
        return bool(self.say(pick["channel"], pick["source_ts"],
                             blocks.clip("📋 *Lista original*\n" + "\n".join(lines), 3000)))

    def start_pick(self, pid: str, chosen: List[int]) -> Optional[List[str]]:
        """Start one task for each checked item. Return the task ids, or None when not possible."""
        pick = self.get_pick(pid)
        if not pick or pick["status"] not in ("open", "planned"):
            return None
        idx = sorted({i for i in chosen if 0 <= i < len(pick["items"])})
        if not idx:
            return None
        if not self.conn.execute("UPDATE picks SET status='started' WHERE id=? AND status IN ('open','planned')",
                                 (pid,)).rowcount:
            return None
        planned = {}
        for g in (pick["plan"] or {}).get("groups", []):
            for it in g["items"]:
                planned[it["i"]] = it
        ids = []
        for i in idx:
            text = pick["items"][i]
            it = planned.get(i) or {}
            sess = it.get("session") or ""
            head = "🧭 Recibido: %s." % clip_title(text)
            root = self.say(pick["channel"], None,
                            head + " Ya tiene sesión; la mando…" if sess else self.received(head))
            if not root:
                continue
            if sess:  # the plan chose the session: skip triage (process_triage posts the route)
                tid = self._insert("task", "matched", clip_title(text), text, pick["channel"], root, None,
                                   match_session=sess, match_label=(it.get("label") or sess)[:80],
                                   match_reason=(it.get("reason") or "")[:160], match_conf="high",
                                   area=self.area_of_session(sess), **self._asked(it.get("where")))
            else:
                tid = self.create_task(pick["channel"], root, None, text, it.get("where"))
            if tid:
                ids.append(tid)
        return ids

    # -- memory and tmux ---------------------------------------------------
    def free_gb(self) -> Optional[float]:
        rc, out = self.sh(["/usr/bin/vm_stat"], 10)
        return parse_free_gb(out) if rc == 0 else None

    def tmux(self, *args: str) -> Tuple[Optional[int], str]:
        return self.sh([self.tmux_bin(), *args], 15)

    def live_sessions(self) -> Optional[List[str]]:
        """Names of tmux sessions that start with task-. None when tmux cannot run."""
        rc, out = self.tmux("list-sessions", "-F", "#{session_name}")
        if rc is None:
            return None
        if rc != 0:
            return []  # no tmux server: no sessions
        return [n for n in out.split() if n.startswith("task-")]

    def slots_used(self, live: List[str]) -> int:
        """How many of the task-* tmux sessions hold a slot. Below the limit: all of them (no bus call). At the
        limit, a session holds a slot only when the bus has it as live, or when it is younger than SLOT_GRACE (it
        did not register yet). A resume that stopped at a start question, or a tmux whose Claude ended, holds no
        slot: on 2026-11-23 three such sessions stopped the queue for 5 hours. When the bus or tmux gives no
        answer, every session counts (the old rule). The free-memory limit stays the same."""
        if len(live) < self.max_tasks():
            return len(live)
        rc, out = self.sh([self.bus_bin(), "sessions", "--json", "--days", "7"], 20)
        if rc != 0:
            return len(live)
        known, rows = set(), 0  # tmux names the bus has as live
        for ln in (out or "").splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if not isinstance(r, dict):
                continue
            rows += 1
            if r.get("state") == "live" and r.get("tmux"):
                known.add(r["tmux"])
        if not rows:
            return len(live)  # an empty answer is not «no session is live»
        rc, out = self.tmux("list-sessions", "-F", "#{session_name} #{session_created}")
        born: Dict[str, float] = {}
        for ln in (out or "").splitlines() if rc == 0 else []:
            name, _, at = ln.strip().partition(" ")
            if at.isdigit():
                born[name] = float(at)
        now = time.time()
        held = [n for n in live if n in known or n not in born or now - born[n] < SLOT_GRACE]
        free = sorted(set(live) - set(held))
        if free != getattr(self, "_no_slot", []):
            self._no_slot = free  # one line for each change, not one for each pass
            log.info("no slot for %d session(s) the bus does not have as live: %s", len(free), " ".join(free) or "-")
        return len(held)

    def ensure_trust(self, work: Path) -> None:
        """Pre-accept Claude Code's folder trust for the work folder (how Claude Code stores it).
        Only a folder inside a trusted root (POLAR_TRUST_ROOTS), never POLAR_TRUST_DENY, ~ or "/"; the keys are the folder, its Git root and the main checkout root."""
        path = Path(os.environ.get("POLAR_CLAUDE_JSON") or Path.home() / ".claude.json")
        try:
            home = Path.home()
            if not in_trust_roots(work, home):
                return
            data = json.loads(path.read_text()) if path.exists() else {}
            projects = data.setdefault("projects", {})
            changed = False
            for key in trust_keys(work, home):
                proj = projects.setdefault(key, {})
                if proj.get("hasTrustDialogAccepted") and proj.get("hasCompletedProjectOnboarding"):
                    continue
                proj["hasTrustDialogAccepted"] = True
                proj["hasCompletedProjectOnboarding"] = True
                changed = True
            if not changed:
                return
            tmp = path.with_name(path.name + ".polar-tmp")
            tmp.write_text(json.dumps(data, indent=2))
            os.replace(tmp, path)
        except Exception as exc:
            log.warning("could not pre-accept folder trust: %s", _code(exc))

    # -- triage: does the task belong to an existing session? ----------------
    def triage_set(self, tid: str, match: Optional[str], label: str = "", confidence: str = "",
                   reason: str = "", where: Optional[str] = None, area: Optional[str] = None,
                   tier: Optional[str] = None) -> bool:
        """The laptop router answers. `match=None` means a new session. Only a `triage` task accepts it.
        `where` says where a new session runs: `laptop` (with grace) or `server` (no grace). None: Polar chooses
        when the task enters the queue (pick_place). `area` says in
        which folder (AREAS) a new session starts. None: DEFAULT_AREA for a new session, the area of the matched
        session for a match (the matched session already works in its folder). `tier` (routine or build, None = not
        set) picks the start model of a new session in the bus (`start-flag --tier`); any other value is refused."""
        if tier is not None and tier not in TIERS:
            return False
        t = self.get(tid)
        if not t or t["status"] != "triage":
            return False
        if where not in (None, *WHERE_VALUES) or (area is not None and area not in AREAS):
            return False
        if not match or confidence not in ("high", "medium"):
            return self._queue(t, where, area=area or DEFAULT_AREA, tier=tier)
        # The area stays on a match too: «No, sesión nueva» or a failed route opens a new session in that folder.
        self.update(tid, status="matched", match_session=match, match_label=label[:80],
                    match_reason=reason[:160], match_conf=confidence, area=area or self.area_of_session(match),
                    tier=tier, **(self._asked(where) if where else {}))
        return True

    def process_triage(self) -> None:
        for t in self.rows("task", "routefail"):
            if self._queue(t):
                self._card_done(t, "No pude entregarlo a %s; abro sesión nueva." % t["match_label"])
        """Post the thread message for each answered triage. A match routes at once (high or medium); no question.
        Rows already in `confirm` (older versions) still end through expire_triage, route_yes and route_new."""
        for t in self.rows("task", "matched"):
            self.update(t["id"], status="routed", route_done=0)
            if t["match_conf"] == "high":
                text = "➡️ Lo mandé a %s: %s" % (t["match_label"], t["match_reason"])
            else:
                text = "➡️ Lo mandé a %s (coincidencia probable): %s" % (t["match_label"], t["match_reason"])
            self.status_line(t["id"], text, blocks.route_blocks(t))  # the «No, sesión nueva» button stays
            ts = (self.get(t["id"]) or {}).get("status_ts")
            if ts:
                self.update(t["id"], card_ts=ts)

    def route_failed(self, tid: str) -> bool:
        """The laptop cannot deliver a routed task (the session is gone). Polar opens a new session."""
        cur = self.conn.execute(
            "UPDATE tasks SET status='routefail', updated_at=? WHERE id=? AND kind='task' AND status='routed'"
            " AND route_done=0", (db.now_iso(), tid))
        return cur.rowcount == 1

    def expire_triage(self) -> None:
        now = time.time()
        for t in self.rows("task", "answering"):  # the worker died: normal triage
            if now - _epoch(t["created_at"]) >= STATUS_TIMEOUT + 30:
                self._back_to_triage(t["id"])
        for t in self.rows("task", "triage"):
            if now - _epoch(t["created_at"]) >= self.triage_timeout():
                if self._queue(t) and self.notices_on():
                    self.say(t["channel"], t["thread_ts"], "Sin respuesta de la laptop; abro sesión nueva.")
        for t in self.rows("task", "confirm"):
            if now - _epoch(t["updated_at"]) >= self.confirm_timeout():
                if self._queue(t):
                    self._card_done(t, "Sin respuesta; abro sesión nueva.")

    def _card_done(self, t: Dict[str, Any], text: str) -> None:
        if not t.get("card_ts"):
            if self.notices_on():
                self.say(t["channel"], t["thread_ts"], text)
            return
        try:
            self.bot.chat_update(channel=t["channel"], ts=t["card_ts"], text=text,
                                 blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}])
            if t["card_ts"] == t.get("status_ts"):
                self.update(t["id"], status_text=text)  # the card is the status message
        except Exception as exc:
            log.error("route card update failed: %s", _code(exc))

    def route_new(self, tid: str) -> bool:
        """The owner says «Sesión nueva» or «No, sesión nueva»."""
        t = self.get(tid)
        if not t or t["status"] not in ("confirm", "routed") or t["route_done"]:
            return False
        if not self._queue(t):
            return False
        self._card_done(t, "🧭 Sesión nueva. La abro…")
        self.status_line(tid, "🧭 Sesión nueva. La abro…")
        return True

    def route_yes(self, tid: str) -> bool:
        t = self.get(tid)
        if not t or t["status"] != "confirm":
            return False
        self.update(tid, status="routed", route_done=0)
        text = "➡️ Lo mandé a %s: %s" % (t["match_label"], t["match_reason"])
        self._card_done(t, text)
        self.status_line(tid, text)
        return True

    def mark_route_done(self, tid: str) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET route_done=1, updated_at=? WHERE id=? AND kind='task' AND status='routed'"
            " AND route_done=0", (db.now_iso(), tid))
        return cur.rowcount == 1

    # -- the loop ----------------------------------------------------------
    def tick(self) -> None:
        self._looks = {}
        try:
            for step in (self.catch_up_due, self.reap, self.follow_bus, self.take_back, self.leader_results, self.process_triage, self.expire_triage, self.process_plans, self.expire_plans, self.launch_queued, self.deliver_steers, self.sweep_steers, self.notify_steers, self.notify_claims,
                         self.refresh_final, self.notify_outcomes, self.watch_coord):
                try:
                    step()
                except Exception as exc:  # one step must not stop the others
                    log.error("task step %s failed: %s", step.__name__, _code(exc))
        finally:
            self._looks = None

    def coord_heartbeat(self) -> Path:
        return Path(os.environ.get("POLAR_COORD_HEARTBEAT")
                    or Path.home() / ".local/state/coord-tick/heartbeat").expanduser()

    def watch_coord(self, now: Optional[float] = None) -> None:
        """Watch the watcher: coord-tick touches its heartbeat on each tick. When the beat is stale, DM the owner
        (at most once per COORD_REPEAT) and ring the phone, and once more when it beats
        again. No heartbeat file: not installed, quiet."""
        now = time.time() if now is None else now
        if now - self._coord_checked < COORD_CHECK_EVERY:
            return
        self._coord_checked = now
        try:
            age = now - self.coord_heartbeat().stat().st_mtime
        except OSError:
            return
        if age < COORD_STALE:
            left = db.get_meta(self.conn, COORD_RANG) or 0
            if left > 0 and alarm.alarm(COORD_ALARM, "Ya volvió: el coordinador del servidor",
                                        "Funciona otra vez. No tienes que hacer nada.", clear=True):
                db.set_meta(self.conn, COORD_RANG, left - 1 or None)
            if self._coord_alert_at is not None:
                self._coord_alert_at = None
                self.say(OWNER_DM, None, "✅ Watchdog: coord-tick volvió a correr en %s." % SERVER_LABEL)
            return
        db.set_meta(self.conn, COORD_RANG, COORD_CLEAR_LOOKS)
        # each look: the command keeps the key quiet for COORD_PUSH_REPEAT, and a push that failed is tried again
        alarm.alarm(COORD_ALARM, "Se paró el coordinador del servidor",
                    f"No se reparten mensajes ni se despiertan sesiones. Reinicia {COORD_TICK_LABEL} en {SERVER_LABEL}.",
                    repeat_min=COORD_PUSH_REPEAT)
        if self._coord_alert_at is not None and now - self._coord_alert_at < COORD_REPEAT:
            return
        self._coord_alert_at = now
        log.error("coord-tick heartbeat is %d min old", int(age // 60))
        self.say(OWNER_DM, None,
                 f"⚠️ Watchdog: coord-tick lleva {int(age // 60)} min sin correr en {SERVER_LABEL}. Sin él no llegan "
                 "respuestas de Slack ni de Polar a las sesiones. Revisa con: "
                 f"`launchctl kickstart -k gui/$(id -u)/{COORD_TICK_LABEL}` en {SERVER_LABEL}.")

    def reap(self) -> None:
        live = self.live_sessions()
        if live is None:
            return
        gone = [t for t in self.rows("task", "running") if t["host"] != "laptop" and t["tmux"] not in live]
        # a laptop task has no tmux session here: the laptop reports its end
        if not gone:
            return
        bus = self.bus_rows()  # one call; None on a failure: the marker rule below decides alone
        for t in gone:
            row = resolve_session(bus, t.get("session_id")) if bus is not None else None
            marker = self.parked_dir() / t["tmux"]
            state = bus_state(row) if row else None
            if state == "closed":
                ended = parse_iso(row.get("ended_at"))
                if ended is not None and time.time() - ended < CLOSE_GRACE:
                    continue  # too fresh (a handoff successor may not exist yet): look again next run
            if state == "live" and server_tmux(row) and row.get("tmux") != t["tmux"] and row["tmux"] in live:
                self.update(t["id"], tmux=row["tmux"], session_id=row["session_id"])  # a wake gave it a new tmux
                continue
            if state == "parked" or (state is None and marker.exists()):
                self.update(t["id"], status="parked", finished_at=db.now_iso())
                try:
                    marker.unlink()
                except OSError:
                    pass
                self.status_line(t["id"], PARKED_LINE)
            else:
                self.update(t["id"], status="done", finished_at=db.now_iso())
                self.finish_line(self.get(t["id"]) or t)

    # -- the bus is the truth about a session ---------------------------------------
    def bus_rows(self, days: int = FOLLOW_BUS_DAYS) -> Optional[Dict[str, Dict[str, Any]]]:
        """All bus sessions of the last `days` days by session id, or None when the call fails or gives no rows."""
        rc, out = self.sh([self.bus_bin(), "sessions", "--json", "--days", str(days)], 20)
        if rc != 0:
            return None
        rows: Dict[str, Dict[str, Any]] = {}
        for ln in (out or "").splitlines():
            try:
                r = json.loads(ln)
            except ValueError:
                continue
            if isinstance(r, dict) and r.get("session_id"):
                rows[str(r["session_id"])] = r
        return rows or None

    def follow_bus(self, force: bool = False, dry_run: bool = False) -> List[Dict[str, Any]]:
        """Make the status of each task follow the bus state of its session. At most once each FOLLOW_BUS_EVERY
        (`force` skips the gate). A bus failure changes nothing. A Slack edit happens only in place (the task has
        a status message); this step never posts. At most FOLLOW_BUS_EDITS_MAX edits in one run. With `dry_run`
        nothing changes. Returns the changes."""
        now = time.monotonic()
        if not force and self._follow_at is not None and now - self._follow_at < FOLLOW_BUS_EVERY:
            return []
        self._follow_at = now
        todo = [t for t in self.rows("task", "running", "parked", "routed")
                if (t.get("match_session") if t["status"] == "routed" else t.get("session_id"))]
        cutoff = (datetime.now(timezone.utc) - timedelta(days=REVIVE_DAYS)).strftime("%Y-%m-%dT%H:%M:%SZ")
        held = {t["session_id"] for t in todo if t["status"] != "routed"}  # an open task already shows this session
        newest: Dict[str, Dict[str, Any]] = {}  # one done task for each session id: the newest
        for t in self.rows("task", "done"):
            if (t["host"] == SERVER_HOST and t.get("session_id") and t["session_id"] not in held
                    and (t.get("finished_at") or "") >= cutoff):
                newest[t["session_id"]] = t  # rows come oldest first
        todo += list(newest.values())
        if not todo:
            return []  # nothing to follow: no bus call
        bus = self.bus_rows()
        if bus is None:
            return []
        live = set(self.live_sessions() or [])  # «running» needs a tmux that exists here, not only a bus row
        for t in todo:  # an open task also shows the session its id resolves to (its newest successor)
            if t["status"] in ("running", "parked"):
                r = resolve_session(bus, t.get("session_id"))
                if r:
                    held.add(str(r["session_id"]))
        changes: List[Dict[str, Any]] = []
        edits = 0
        for t in todo:
            if time.time() - _epoch(t.get("updated_at") or "") < FOLLOW_QUIET:
                continue  # another path (launch, claim, route-done, a steer) may be moving it
            ch = self.follow_plan(t, bus, live)
            if not ch:
                continue
            if t["status"] == "done" and ch["fields"].get("session_id", t["session_id"]) in held:
                continue  # its successor already shows on another open task: do not show it twice
            if t["status"] == "done":
                held.add(ch["fields"].get("session_id", t["session_id"]))
            if ch["edit"]:
                if edits >= FOLLOW_BUS_EDITS_MAX:
                    continue
                edits += 1
            changes.append(ch)
            if dry_run:
                continue
            fields = dict(ch["fields"], updated_at=db.now_iso())
            cur = self.conn.execute("UPDATE tasks SET %s WHERE id=? AND status=?" % ", ".join(k + "=?" for k in fields),
                                    list(fields.values()) + [t["id"], t["status"]])
            if cur.rowcount != 1:
                continue  # the row moved under us: skip it and its edit
            log.info("follow_bus: task %s %s -> %s (bus %s)", t["id"], ch["old"], ch["new"], ch["bus"])
            if ch["text"]:
                self.edit_in_place(t, ch["text"])
        return [{k: v for k, v in c.items() if k not in ("fields", "text")} for c in changes]

    def take_back(self) -> int:
        """Give the server the tasks that the laptop claimed and then closed on: the bus never saw the session and the
        laptop is away. Two looks, TAKE_BACK_CONFIRM apart, with none between them that says otherwise: after an
        outage of the server a session that works may still have its registration on the way. A new daemon starts
        the count again. At most once each FOLLOW_BUS_EVERY, and no bus call with no such row. Any doubt (a bus error,
        a laptop that is there: it settles its own claims) changes nothing. Returns how many it took back."""
        now = time.monotonic()
        if self._back_at is not None and now - self._back_at < FOLLOW_BUS_EVERY:
            return 0
        self._back_at = now
        first, self._lost = self._lost, {}  # only what this look confirms goes back in
        todo = [t for t in self.rows("task", "running") if t["host"] == "laptop" and t.get("session_id")
                and t.get("started_at") and time.time() - _epoch(t["started_at"]) > TAKE_BACK_AFTER]
        if not todo or not place.laptop_gone(self.sh, self.bus_bin(), TAKE_BACK_AFTER):
            return 0
        n = 0
        for t in todo:
            key = (t["id"], t["session_id"])
            row = self.bus_json("session", t["session_id"])
            if not isinstance(row, dict):
                break  # a bus that hangs costs one timeout, not one for each task
            if row:
                continue
            since = first.get(key, now)
            if now - since < TAKE_BACK_CONFIRM:
                self._lost[key] = since
            elif self.unclaim(*key, "la laptop se cerró al abrirla"):
                log.info("take_back: task %s, session %s never began", *key)
                n += 1
        return n

    def follow_plan(self, t: Dict[str, Any], bus: Dict[str, Dict[str, Any]],
                    live: Optional[set] = None) -> Optional[Dict[str, Any]]:
        """The change that makes task `t` match its bus session, or None. `live`: the task-* tmux names here."""
        st = t["status"]
        sid = t.get("match_session") if st == "routed" else t.get("session_id")
        if st == "routed" and not t.get("route_done"):
            return None
        if not sid:
            return None
        row = resolve_session(bus, sid)
        if not row:
            return None  # unknown session: leave the task alone
        state = bus_state(row)
        up = state == "live" and server_tmux(row) and row["tmux"] in (live or ())  # a stale «live» row has no tmux
        fields: Dict[str, Any] = {}
        text = ""
        new = st
        if t["host"] == "laptop":
            if st == "routed" or state != "closed":
                return None
            ended = parse_iso(row.get("ended_at"))
            if ended is None or time.time() - ended < LAPTOP_CLOSE_GRACE:
                return None
            new = "done"
        elif st == "done":
            if not up:
                return None
            new, text = "running", "▶️ Corre otra vez."  # a relay resumed it: same id, live again
            fields.update(tmux=row["tmux"], session_id=row["session_id"], finished_at=None)
        elif state == "closed":
            ended = parse_iso(row.get("ended_at"))
            if ended is not None and time.time() - ended < CLOSE_GRACE:
                return None  # an ended_at that does not parse counts as old: the task must not run for ever
            new = "done"
        elif st in ("running", "routed") and state == "parked":
            new, text = "parked", PARKED_LINE
        elif st in ("running", "parked", "routed") and up:
            if st == "parked":
                new, text = "running", "▶️ Corre otra vez."
            if row["tmux"] != t.get("tmux") or row["session_id"] != t.get("session_id"):
                new = "running"
                fields.update(tmux=row["tmux"], session_id=row["session_id"])
        if new == st and not fields:
            return None
        if st == "routed" and row["session_id"] != sid and str(row["session_id"]) != str(t.get("match_session")):
            full = canonical_session(bus, sid)
            if full:
                fields["match_session"] = full  # a short id on the task becomes the full bus id
        if new == "done" and st != "done":
            if st != "routed":
                text = self.done_text(t)
            if not t.get("finished_at"):
                fields["finished_at"] = db.now_iso()
        if new != st:
            fields["status"] = new
        edit = bool(text) and self.can_edit(t, text)
        if text:
            fields["status_text"] = text
        return {"task": t["id"], "old": st, "new": new, "bus": state, "edit": edit,
                "fields": fields, "text": text}

    def can_edit(self, t: Dict[str, Any], text: str) -> bool:
        return bool(t.get("status_ts")) and self.notices_on() and self.bot is not None \
            and t.get("status_text") != text

    def edit_in_place(self, t: Dict[str, Any], text: str) -> None:
        """Edit the status message of a task. Never post: no message, no edit. status_text is stored already."""
        if not self.can_edit(t, text):
            return
        try:
            self.bot.chat_update(channel=t["channel"], ts=t["status_ts"], text=text,
                                 blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": text}}])
        except Exception as exc:
            log.warning("status edit failed for task %s: %s", t["id"], _code(exc))

    def launch_queued(self) -> None:
        live = self.live_sessions()
        if live is None:
            return
        queued = self.rows("task", "queued")
        now = time.time()
        used: Optional[int] = None  # read once each tick, and only when a task can start
        waiting = len([t for t in queued if is_leader(t) and t.get("where_hint") == "server"
                       and not t.get("delivered_at")])  # as leader_open counts them
        for pos, t in enumerate(queued):
            if t.get("where_hint") == "laptop-only":
                continue  # a handoff: only the laptop takes it
            here = t.get("where_hint") == "server"
            if not here and now - _epoch(t.get("placed_at") or t["updated_at"]) < self.laptop_grace(t["auto_placed"]):
                continue  # the laptop may claim it first
            wait = {} if here or not t.get("place_by") else {"place_why": BOTH_FULL}  # the laptop may still take it
            if is_leader(t) and self.leader_open("server") - (waiting if here else 0) >= LEADER_OPEN_MAX:
                # A laptop task that the laptop did not take: here it would use a slot of the server. It waits.
                # One that the laptop gave back (unclaim) has the hint server and counts only what already runs.
                if not t["queue_notified"] and self._tell_waits(t["id"], **wait):
                    self.status_line(t["id"], "⏳ En cola: la laptop no la tomó y %s ya tiene %d tareas del "
                                              "líder." % (SERVER_LABEL, LEADER_OPEN_MAX))
                continue
            free = self.free_gb()
            if used is None:
                used = self.slots_used(live)
            ok = used < self.max_tasks() and (free is None or free >= self.min_free_gb())
            if ok:
                self.launch(t)
                return  # one launch each tick: memory settles between starts
            if not t["queue_notified"] and self._tell_waits(t["id"], **wait):
                self.status_line(t["id"], "⏳ En cola: %d antes" % (used + pos))

    def _tell_waits(self, tid: str, **fields: Any) -> bool:
        """Mark a queued task as waiting. False when the laptop claimed it in this moment: its row stays as it is."""
        fields.update(queue_notified=1, updated_at=db.now_iso())
        return self.conn.execute("UPDATE tasks SET %s WHERE id=? AND status='queued'" % ", ".join(
            k + "=?" for k in fields), list(fields.values()) + [tid]).rowcount == 1

    def launch(self, t: Dict[str, Any]) -> bool:
        claude = self.claude_bin()
        work = self.work_dir(t.get("area"))
        name = "task-" + t["id"]
        if not claude:
            self.update(t["id"], status="failed", finished_at=db.now_iso())
            self.say(t["channel"], t["thread_ts"], "⚠️ No encuentro claude en %s." % SERVER_LABEL)
            self.tell_leader(t, "no encuentro claude en %s" % SERVER_LABEL)
            return False
        # Take the task first: the laptop may claim it in the same moment (overflow). Only one of the two wins.
        cur = self.conn.execute(
            "UPDATE tasks SET status='running', updated_at=?,"
            " place_by=CASE where_hint WHEN 'laptop' THEN 'grace' ELSE place_by END,"
            " place_why=CASE where_hint WHEN 'laptop' THEN ? ELSE place_why END"
            " WHERE id=? AND kind='task' AND status='queued'",
            (db.now_iso(), "En %s: la laptop no la tomó" % SERVER_LABEL, t["id"]))
        if cur.rowcount != 1:
            return False
        try:  # the task is ours now: a start that cannot write its files ends as failed, it does not stay «running»
            work.mkdir(parents=True, exist_ok=True)
            self.ensure_trust(work)
            sid = str(uuid.uuid4())
            brief = fill_thread(BRIEF + (ROUTINE_LINE if t.get("tier") == "routine" else ""), t["thread_ts"],
                                id=t["id"], text=t["text"],
                                channel=OWNER_DM, session=sid,
                                polar_bin=POLAR_BIN, where=SERVER_NAME or "a headless server",
                                extra_rules=_extra_rules())
            bdir = db.data_dir() / "briefs"
            bdir.mkdir(parents=True, exist_ok=True)
            bfile = bdir / (name + ".txt")
            bfile.write_text(brief)
        except OSError as e:
            log.warning("launch %s: %s", t["id"], type(e).__name__)
            self.update(t["id"], status="failed", finished_at=db.now_iso())
            self.say(t["channel"], t["thread_ts"],
                     "⚠️ No pude preparar la sesión en %s (%s)." % (SERVER_LABEL, type(e).__name__))
            self.tell_leader(t, "no pude preparar la sesión en %s" % SERVER_LABEL)
            return False
        path_env = os.pathsep.join([os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin",
                                    "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        extra = os.environ.get("POLAR_CLAUDE_ARGS", "--permission-mode auto")  # same mode as laptop sessions
        flag = self.start_model_flag(sid, t.get("text") or "", t.get("tier"), t.get("effort"))  # the bus holds the rule and records the choice
        cmd = "env PATH=%s POLAR_TASK_ID=%s POLAR_SESSION_ID=%s %s %s %s--session-id %s \"$(cat %s)\"" % (
            shlex.quote(path_env), t["id"], sid, shlex.quote(claude), extra, flag, sid,
            shlex.quote(str(bfile)))
        rc, _ = self.tmux("new-session", "-d", "-s", name, "-c", str(work), cmd)
        if rc != 0:
            self.update(t["id"], status="failed", finished_at=db.now_iso())
            self.say(t["channel"], t["thread_ts"], "⚠️ No pude abrir la sesión en %s." % SERVER_LABEL)
            self.tell_leader(t, "no pude abrir la sesión en %s" % SERVER_LABEL)
            return False
        self.update(t["id"], status="running", tmux=name, session_id=sid, started_at=db.now_iso())
        self.status_line(t["id"], "▶️ Abrí \"%s\" en %s (%s). En la laptop aparece como pestaña ☁️." % (
            t["title"], SERVER_LABEL, name))
        return True

    def start_model_flag(self, sid: str, text: str, tier: Optional[str] = None, effort: Optional[str] = None) -> str:
        """The --model flag of a new task session. The rule lives in the bus (`agent-bus start-flag`): opus, fable
        for a hard task ([difícil], [dificil] or [fable] in `text`), env AGENT_TASK_MODEL wins (empty: no flag),
        opus while the weekly Fable limit is used up. The bus also records the choice for `sid`, so a handoff, a
        wake or a resume keeps it. No answer (old bus, timeout, odd text): `--model opus `, never no flag: without
        one the session takes the default of ~/.claude/settings.json and may stop at a model-limit question.
        `tier` routine or build goes to the bus as `--tier`. An old bus ignores the option and gives opus, as before.
        `effort`: the level asked for the task. With `--with-effort` the bus adds and records that level, or the
        default of the tier. A bus that names none (older, or no answer): want_effort adds it here."""
        want = want_effort(effort, tier)
        cmd = [self.bus_bin(), "start-flag", "--session", sid, "--text=" + text]
        if tier in TIERS:
            cmd += ["--tier", tier]
        cmd += ["--with-effort"] + (["--effort", effort] if effort in EFFORTS else [])
        try:
            rc, out = self.sh(cmd, BUS_START_TIMEOUT)
        except Exception:  # noqa: BLE001 - the launch must not fail on the bus
            rc, out = None, ""
        return parse_model_flag(rc, out, START_FALLBACK, want)

    def resume_model_flag(self, session_id: str) -> str:
        """The --model flag of a resumed session: what `agent-bus resume-flag` answers (the model the bus saved for
        the session; it applies env AGENT_TASK_MODEL itself). Anything else (old bus, timeout, odd text): no flag,
        so the native resume keeps the model the session was saved on. The answer also has the effort of the session.
        When it names none: only the level asked for its task, never the tier default (the session may have changed)."""
        try:
            rc, out = self.sh([self.bus_bin(), "resume-flag", session_id, "--with-effort"], BUS_QUICK_TIMEOUT)
        except Exception:  # noqa: BLE001
            rc, out = None, ""
        t = self.conn.execute("SELECT effort FROM tasks WHERE session_id=? AND kind='task' "
                              "ORDER BY created_at DESC LIMIT 1", (session_id,)).fetchone()
        return parse_model_flag(rc, out, "", want_effort(t["effort"], None) if t else "")

    def resume_session(self, session_id: str) -> bool:
        """Start `claude --resume <id>` in tmux `task-<first 8>`. Do nothing when that session lives.
        The session keeps its saved model (see resume_model_flag)."""
        if not db.SESSION_ID_RE.match(session_id or ""):
            return False
        name = "task-" + session_id[:8]
        live = self.live_sessions()
        claude = self.claude_bin()
        if live is None or name in live or not claude:
            return False
        work = self.work_dir(self.area_of_session(session_id))  # --resume finds a transcript only in its folder
        work.mkdir(parents=True, exist_ok=True)
        self.ensure_trust(work)
        path_env = os.pathsep.join([os.path.expanduser("~/.local/bin"), "/opt/homebrew/bin",
                                    "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"])
        extra = os.environ.get("POLAR_CLAUDE_ARGS", "--permission-mode auto")
        cmd = "env PATH=%s POLAR_SESSION_ID=%s %s %s %s--resume %s %s" % (
            shlex.quote(path_env), shlex.quote(session_id), shlex.quote(claude), extra,
            self.resume_model_flag(session_id), shlex.quote(session_id), shlex.quote(RESUME_PROMPT))
        rc, _ = self.tmux("new-session", "-d", "-s", name, "-c", str(work), cmd)
        return rc == 0

    # -- laptop placement -----------------------------------------------------
    def queue_list(self) -> List[Dict[str, Any]]:
        # overflow: the server could not start it (slots full or low memory), so the laptop may take it even when
        # where_hint is server (coordination slice 6). Not a task that has to run on the server (`fixed`).
        # `cwd`: the folder of the new session, as ~/<name> (each machine has its own home).
        return [dict(public_triage(t), tier=t.get("tier"), effort=t.get("effort"),
                     where_hint=t.get("where_hint") or DEFAULT_WHERE,
                     overflow=bool(t.get("queue_notified")) and not self.fixed(t), area=self.area_or_default(t),
                     auto_placed=bool(t.get("auto_placed")), place_by=t.get("place_by"), place_why=t.get("place_why"),
                     requester=t.get("requester"),  # server-tasks tells this session when its step cannot start
                     cwd="~/" + AREAS[self.area_or_default(t)][1])
                for t in self.rows("task", "queued")]

    @staticmethod
    def area_or_default(t: Dict[str, Any]) -> str:
        return t.get("area") if t.get("area") in AREAS else DEFAULT_AREA

    @staticmethod
    def fixed(t: Dict[str, Any]) -> bool:
        """Only the server may run it: the task names it, or somebody asked for it. The same rule is in `claim`."""
        return t.get("where_hint") == "server" and t.get("place_by") in ("given", "tied")

    def claim(self, tid: str, host: str, tab: str, session: str, pane: str = "") -> bool:
        """The laptop takes a queued task. Atomic: only one of laptop and server wins. A task that is `fixed` to
        the server is refused."""
        now = db.now_iso()
        cur = self.conn.execute(
            "UPDATE tasks SET status='running', host=?, session_id=?, asked_by=requester, requester=?, laptop_tab=?,"
            " notified=0, started_at=?, updated_at=?,"
            " place_by=CASE where_hint WHEN 'server' THEN 'overflow' ELSE place_by END,"
            " place_why=CASE where_hint WHEN 'server' THEN ?"
            " WHEN 'laptop' THEN CASE WHEN auto_placed THEN 'Laptop libre' ELSE 'Pedida para la laptop' END"
            " ELSE place_why END"
            " WHERE id=? AND kind='task' AND status='queued'"
            " AND NOT (where_hint='server' AND COALESCE(place_by,'') IN ('given','tied'))",
            (host, session, ("%s %s" % (session, pane)).strip(), tab, now, now,
             "En la laptop: %s lleno" % SERVER_LABEL, tid))
        return cur.rowcount == 1  # notify_claims posts the thread message (the CLI has no Slack client)

    def unclaim(self, tid: str, session: str, why: str = "") -> bool:
        """The laptop gives back a task it claimed and could not open. Only the session that holds it can, while it
        runs: a second or late call changes nothing. The server takes it with no grace (a `laptop-only` step waits
        for the laptop again), and `requester` is again who asked for the task."""
        why = " ".join((why or "").split())[:80] or "la laptop no pudo abrirla"
        now = db.now_iso()
        cur = self.conn.execute(
            "UPDATE tasks SET status='queued', requester=asked_by, asked_by=NULL, session_id=NULL, laptop_tab=NULL,"
            " host=?, started_at=NULL, notified=0, queue_notified=0, updated_at=?, placed_at=?,"
            " place_by=CASE where_hint WHEN 'laptop-only' THEN place_by ELSE 'grace' END,"
            " place_why=CASE where_hint WHEN 'laptop-only' THEN 'Espera a la laptop: ' ELSE ? END || ?,"
            " where_hint=CASE where_hint WHEN 'laptop-only' THEN 'laptop-only' ELSE 'server' END"
            " WHERE id=? AND kind='task' AND status='running' AND host='laptop' AND session_id=? AND session_id<>''",
            (SERVER_HOST, now, now, "En %s: " % SERVER_LABEL, why, tid, session))
        return cur.rowcount == 1

    def task_done(self, tid: str) -> bool:
        """The laptop reports that the tab of a laptop task closed."""
        cur = self.conn.execute(
            "UPDATE tasks SET status='done', notified=0, finished_at=?, updated_at=? WHERE id=?"
            " AND kind='task' AND host='laptop' AND status='running'", (db.now_iso(), db.now_iso(), tid))
        return cur.rowcount == 1

    def notify_claims(self) -> None:
        """Post the thread message for a laptop task that started or ended."""
        for t in self.rows("task", "running", "done"):
            if t["host"] != "laptop" or t["notified"]:
                continue
            self.update(t["id"], notified=1)
            if t["status"] == "running":
                self.status_line(t["id"], "▶️ Abrí \"%s\" en la laptop (pestaña %s)." % (t["title"], t["laptop_tab"]))
            else:
                self.finish_line(self.get(t["id"]) or t)

    def laptop_steers(self) -> List[Dict[str, Any]]:
        """Undelivered steers for the laptop: tab steers, and steers for a task that runs on the laptop."""
        out = []
        for s in self.rows("steer", "new"):
            if s["target_task"]:
                t = self.get(s["target_task"])
                if not t or t["host"] != "laptop" or t["status"] != "running":
                    continue
                s["requester"] = t["requester"]
            out.append(public_steer(s))
        return out

    # -- steering ----------------------------------------------------------
    def _box(self, name: str) -> str:
        """The pane behind a session name. It changes when the session starts again (its input box is empty then)."""
        rc, out = self.tmux("display-message", "-p", "-t", "=" + name + ":", "#{pane_id} #{pane_pid}")
        return (out or "").strip() if rc == 0 else ""

    def type_into(self, name: str, text: str) -> bool:
        """Type one line into a tmux session and press Enter. A long line goes in parts, never cut.

        When a step fails, the meta key `typing:<name>` keeps how many parts are in the input box, and the next try
        goes on from there. Nothing is deleted from the box: a person may have typed in it too. Another line for the
        same session first finishes the pending one; the retry of that one then types nothing (`done`)."""
        line = " ".join(text.split())
        key, box = "typing:" + name, self._box(name)
        st = db.get_meta(self.conn, key)
        if not isinstance(st, dict) or st.get("box") != box:
            st = {"box": box, "line": None, "parts": 0, "done": []}
        now = time.time()
        done = [d for d in st["done"] if now - d[1] < TYPE_DONE_AGE]
        old, parts = st["line"], st["parts"]
        if old is not None and old != line:
            parts = self._type_parts(name, old, parts)
            if parts >= 0:
                db.set_meta(self.conn, key, {"box": box, "line": old, "parts": parts, "done": done})
                return False
            done.append([old, now])
            parts = 0
        ok = any(d[0] == line for d in done)
        if ok:
            done = [d for d in done if d[0] != line]
        else:
            parts = self._type_parts(name, line, parts)
            ok = parts < 0
        if ok or parts == 0:
            left = {"box": box, "line": None, "parts": 0, "done": done} if done else None
        else:
            left = {"box": box, "line": line, "parts": parts, "done": done}
        if left or st["line"] is not None or st["done"]:
            db.set_meta(self.conn, key, left)
        return ok

    def _type_parts(self, name: str, line: str, start: int) -> int:
        """Type the parts of `line` from number `start`, then Enter. Return -1 when all went in, else how many parts
        are in the box."""
        size = TYPE_WHOLE if len(line) <= TYPE_WHOLE else TYPE_CHUNK
        chunks = [line[i:i + size] for i in range(0, len(line) or 1, size)]
        for n in range(start, len(chunks)):
            part = chunks[n]
            if part.endswith(";"):  # tmux reads a last «;» as the end of the command and drops it
                part = part[:-1] + "\\;"
            rc, _ = self.tmux("send-keys", "-t", "=" + name + ":", "-l", "--", part)
            if rc != 0:
                return n
        self.sleep(0.5)
        rc, _ = self.tmux("send-keys", "-t", "=" + name + ":", "Enter")
        return -1 if rc == 0 else len(chunks)

    def deliver_steers(self) -> None:
        for s in self.rows("steer", "new"):
            if not s["target_task"]:
                continue  # a laptop steer: the laptop relay takes it
            t = self.get(s["target_task"])
            if t and t["host"] == "laptop":
                continue  # the laptop delivers it (`polar steers`)
            if not t:
                self.rescue_steer(s, "la tarea ya no existe")
                continue
            if t["status"] in PRE_RUN_STATUSES:
                continue  # the task has no session yet: the steer stays `new` and goes out when it has one
            if t["status"] in ("parked", "done") and t.get("session_id"):
                self.send_via_bus(s, t["session_id"], t.get("tmux") or "")  # the bus resumes it
                continue
            if t["status"] != "running":
                self.rescue_steer(s, "la sesión está en estado «%s»" % t["status"], t)
                continue
            if self.type_into(t["tmux"], s["text"]):
                self.update(s["id"], status="delivered", notified=1)
                self.update(t["id"])  # new activity: the laptop may open its tab again
                self.say(s["channel"], s["thread_ts"], "↪️ Enviado a la sesión")

    # -- steers that no relay took ----------------------------------------------
    def relay_wait(self) -> float:
        """How long a steer waits for the laptop relay: three of its polls (a poll that is slow or skipped, then
        one more), so a live laptop session is never typed into twice."""
        return 3 * env_float("POLAR_RELAY_POLL", RELAY_POLL)

    def bus_bin(self) -> str:
        return os.environ.get("AGENT_BUS_BIN") or str(Path.home() / ".local/bin/agent-bus")

    def bus_deliver(self, sid: str, text: str, place: str, ref: str,
                    channel: str = "", thread: str = "") -> Tuple[bool, str]:
        """Hand `text` to a session through `agent-bus deliver`. It types into a live session, queues for the laptop,
        or resumes a parked or closed one. Return (the bus took it, the reason in Spanish when not). «queued»
        means the bus holds it and tries again by itself; --ref makes a repeat do nothing. «router inbox» means
        the bus found no place to type and gave the text to the Slack router, which finds the session: the reason
        is then ROUTER_HAS_IT and the owner must not write it again (two copies)."""
        argv = [self.bus_bin(), "deliver", sid, "--from", "polar", "--ref", ref,
                "--text", "Polar (owner): " + " ".join(text.split())
                + (("\n\n[" + ANSWER_RULE.format(thread=thread, channel=channel) + "]") if thread and channel
                   else "")]
        if place and re.fullmatch(r"[\w.:-]+", place):
            argv += ["--place", place]
        rc, out = self.sh(argv, BUS_TIMEOUT)
        out = (out or "").strip()
        if rc is None:
            return False, UNSURE_WHY
        if rc != 0:
            return False, "el bus no conoce esa sesión"
        if out.startswith(("delivered", "left in", "met ", "queued", "not typed")):
            return True, ""
        if out.startswith("duplicate"):  # «duplicate of N: <first outcome>»
            return True, ROUTER_HAS_IT if "router inbox" in out else ""
        if out.startswith("router inbox"):
            return True, ROUTER_HAS_IT
        return False, "no encontré dónde escribirle a esa sesión"

    def send_via_bus(self, s: Dict[str, Any], sid: str, place: str = "") -> bool:
        """Claim one steer (atomic: `polar steer-done` and the sweep cannot both take it), hand it to the bus, and
        mark it. On failure the owner reads a line and the steer is dropped. Return True when the bus took it."""
        cur = self.conn.execute(
            "UPDATE tasks SET status='sending', updated_at=? WHERE id=? AND kind='steer' AND status='new'",
            (db.now_iso(), s["id"]))
        if cur.rowcount != 1:
            return False
        ok, why = self.bus_deliver(sid, s["text"], place, "polar-steer:" + s["id"],
                                  s.get("channel") or "", s.get("thread_ts") or "")
        if ok:
            self.update(s["id"], status="delivered", notified=1)
            self.say(s["channel"], s["thread_ts"], why or "↪️ Enviado a la sesión")
            return True
        if why == UNSURE_WHY:
            self.unsure_steer(s, why)
        else:
            self.rescue_steer(s, why)
        return False

    def unsure_steer(self, s: Dict[str, Any], why: str) -> None:
        """The bus may have typed the text: never open a task (two copies). Warn in the thread and quote the text."""
        cur = self.conn.execute(
            "UPDATE tasks SET status='dropped', notified=1, updated_at=? WHERE id=? AND kind='steer'"
            " AND status IN ('new','sending')", (db.now_iso(), s["id"]))
        if cur.rowcount != 1:
            return
        self.say(s["channel"], s["thread_ts"],
                 "⚠️ No pude confirmar si tu mensaje llegó a la sesión (%s). Revisa antes de escribirlo otra vez. "
                 "Tu texto, para que no se pierda:\n> %s" % (why, " ".join((s["text"] or "").split())))

    def _steer_context(self, s: Dict[str, Any], t: Optional[Dict[str, Any]]) -> Tuple[str, str]:
        """(what the owner answers, how it ended) for a steer whose session cannot take it."""
        if t is None and s.get("target_task"):
            t = self.get(s["target_task"])
        if t:
            r = self.report_for(t)
            last = ("informe «%s»: %s" % (r["title"], (r.get("draft_text") or "")[:MAX_CARD_QUOTE // 3])) if r \
                else "sin informe (estado %s)" % t["status"]
            return "la tarea «%s»" % t["title"], last
        req = self.conn.execute("SELECT * FROM requests WHERE dm_ts=?", (s.get("thread_ts"),)).fetchone() \
            if s.get("thread_ts") else None
        if req:
            req = db._row(req)
            return "la tarjeta «%s»" % req["title"], outcome_line(req)
        return "este hilo", "sin dato"

    def rescue_steer(self, s: Dict[str, Any], why: str = "", t: Optional[Dict[str, Any]] = None) -> bool:
        """A thread reply never drops. When no session can take the steer, the text opens a new task in the same
        thread (title and last outcome of the old task as context) and the owner reads which way it went. Only a
        hard error leaves the text in the thread so it is not lost. Return True when a task started."""
        cur = self.conn.execute(
            "UPDATE tasks SET status='rescued', notified=1, updated_at=? WHERE id=? AND kind='steer'"
            " AND status IN ('new','sending')", (db.now_iso(), s["id"]))
        if cur.rowcount != 1:
            return False
        tid: Optional[str] = None
        try:
            what, last = self._steer_context(s, t)
            text = (s["text"] or "").strip()
            body = ("Sobre %s: %s\n\n[Polar: el dueño escribió esto en el hilo de %s, pero su sesión ya no lo recibe%s. "
                    "Último resultado: %s. Si una sesión ya lleva este tema, es de ella.]" % (
                        what, text, what, " (%s)" % why if why else "", last))
            if s.get("thread_ts"):
                tid = self._insert_new(clip_title(body), body, s["channel"], s["thread_ts"], "steer:" + s["id"])
        except Exception:
            log.exception("steer %s could not open a task", s["id"])
        if tid:
            self.status_line(tid, self.received(
                "🧭 La sesión de esta conversación ya no recibe mensajes: tu texto abre una tarea nueva aquí."))
            return True
        self.update(s["id"], status="dropped", notified=1)
        self.say(s["channel"], s["thread_ts"],
                 "⚠️ Error: no pude abrir una tarea con tu mensaje. Tu texto, para que no se pierda:\n> %s"
                 % " ".join((s["text"] or "").split()))
        return False

    def sweep_steers(self) -> None:
        """A steer for a laptop session that the relay did not take within `relay_wait` goes through the bus. A steer
        older than 24 hours becomes `expired` with no message. Never lose a steer in silence."""
        now = time.time()
        for s in self.rows("steer", "sending"):
            if now - _epoch(s["updated_at"]) >= SENDING_STALE:  # the process died after the claim
                self.unsure_steer(s, "no pude confirmar el envío")
        for s in self.rows("steer", "new"):
            age = now - _epoch(s["created_at"])
            if age >= STEER_EXPIRE:
                self.rescue_steer(s, "nadie lo tomó en 24 horas")
                continue
            if age < self.relay_wait() or s["target_tab"]:
                continue  # a tab steer names a pane number: only the relay can type it
            t = self.get(s["target_task"]) if s["target_task"] else None
            if s["target_task"]:
                if not t or t["host"] != "laptop":
                    continue  # a server task: deliver_steers owns it
                req = (t.get("requester") or "").split()
                sid, place = t.get("session_id") or "", (req[1] if len(req) > 1 else "")
            else:
                parts = real_requester(s["requester"]).split()
                sid, place = (parts[0] if parts else ""), (parts[1] if len(parts) > 1 else "")
            if not SESSION_ID.fullmatch(sid):
                self.rescue_steer(s, "la tarjeta no dice quién la hizo", t)
                continue
            self.send_via_bus(s, sid, place)

    def notify_steers(self) -> None:
        """Tell the owner about steers that the laptop delivered."""
        for s in self.conn.execute(
                "SELECT * FROM tasks WHERE kind='steer' AND status='delivered' AND notified=0").fetchall():
            s = dict(s)
            where = "a la pestaña %d" % s["target_tab"] if s["target_tab"] else "a la sesión"
            self.update(s["id"], notified=1)
            self.say(s["channel"], s["thread_ts"], "↪️ Enviado %s" % where)

    def mark_steer_done(self, sid: str) -> bool:
        cur = self.conn.execute(
            "UPDATE tasks SET status='delivered', updated_at=? WHERE id=? AND kind='steer' AND status='new'",
            (db.now_iso(), sid))
        return cur.rowcount == 1

    # -- card outcomes for server sessions ----------------------------------
    def bus_took(self, rows: List[Dict[str, Any]], resumed: bool) -> Callable[[Dict[str, Any]], Optional[bool]]:
        """For each decided card: True, polar-notify hands its answer over through the bus; False, type it here; None,
        wait. In its own tmux (task-<id>) Polar types at once when there is no bus row, and after BUS_ANSWER_WAIT when
        the bus does not answer. In a resumed one the bus has the answer, so a missing row waits BUS_ROW_WAIT: it stays
        missing when polar-notify left the answer to Polar just before the session parked."""
        got = self.bus_json("deliveries", "--json", "--max", str(BUS_ROWS)) if rows else None
        seen = [d for d in got if isinstance(d, dict)] if isinstance(got, list) else None
        refs = [str(d.get("ref") or "") for d in seen or []]
        oldest = min([_epoch(d.get("created_at") or "") for d in seen or []], default=0.0)
        now = time.time()

        def took(r: Dict[str, Any]) -> Optional[bool]:
            ref = "polar:%s:%s" % (r["id"], r["status"])
            if any(x == ref or x.startswith(ref + "#") for x in refs):
                return True
            decided = _epoch(r.get("decided_at") or r.get("updated_at") or "")
            if not resumed:
                return None if seen is None and now - decided < BUS_ANSWER_WAIT else False
            if seen is None or now - decided < BUS_ROW_WAIT:
                return None
            return decided < oldest  # older than every row that was read: its row can be out of view, do not repeat it
        return took

    def notify_outcomes(self) -> None:
        """Type the owner's answer into the session that asked (requester «<sid> task-<id>»), once: polar-notify gives an
        answer to the bus when the session is parked, closed or handed off, and when it was resumed under another tmux
        name (task-w<sid8>). It has no session to give it to when the card names none: that one is typed here."""
        for t in self.rows("task", "running"):
            if t["host"] == "laptop":
                continue
            qs = ",".join("?" * len(FINAL))
            rows = self.conn.execute(
                "SELECT * FROM requests WHERE requester LIKE ? AND status IN (%s)"
                " AND id NOT IN (SELECT request_id FROM task_notes)" % qs,
                ["%task-" + t["id"]] + list(FINAL)).fetchall()
            cards = [db._row(r) for r in rows]
            resumed = t["tmux"] != "task-" + t["id"]
            asks = [r for r in cards if not _nothing_to_do(r) and not (resumed and _names_session(r) and _bus_skips(r))]
            took = self.bus_took([r for r in asks if _names_session(r)], resumed)
            for r in cards:
                if r not in asks:
                    self.conn.execute("INSERT OR IGNORE INTO task_notes VALUES (?)", (r["id"],))
                    continue
                has = _names_session(r) and took(r)
                if has:
                    self.conn.execute("INSERT OR IGNORE INTO task_notes VALUES (?)", (r["id"],))
                if has is not False:
                    continue
                if not self.type_into(t["tmux"], outcome_line(r)):
                    n = self._type_fails.get(r["id"], 0)
                    self._type_fails[r["id"]] = n + 1
                    if n % 60 == 0:  # first failure, then every 60th
                        log.warning("could not type the answer of card %s into %s (%d failures)",
                                    r["id"], t["tmux"], n + 1)
                    continue  # not noted: the next tick tries again
                self._type_fails.pop(r["id"], None)
                self.conn.execute("INSERT OR IGNORE INTO task_notes VALUES (?)", (r["id"],))
                self.update(t["id"])


def _nothing_to_do(r: Dict[str, Any]) -> bool:
    """«Visto» or «Reanudar» on a report: nothing for the session to do."""
    return r["kind"] == "report" and r["status"] in ("chosen", "discarded", "expired")


def _bus_skips(r: Dict[str, Any]) -> bool:
    """polar-notify writes no bus row for these on purpose: a newer card replaced it, or it is a «Te espera» card that
    ends with nothing to say (its quiet_waiting)."""
    if r["status"] == "replaced":
        return True
    if not (r.get("title") or "").startswith("Te espera: "):
        return False
    res = r.get("result") or {}
    said = (res.get("answers") or {}).get("respuesta") or {}
    return r["status"] in ("discarded", "expired", "skipped") or (
        r["status"] == "answered" and said.get("option") == "nada" and not (res.get("note") or "").strip())


def _names_session(r: Dict[str, Any]) -> bool:
    """The requester is a session: «<sid> <tmux>», or «prod-op <op id> <sid> <tmux>» (as polar-notify reads it)."""
    parts = (r.get("requester") or "").split()
    parts = parts[2:] if parts[:1] == ["prod-op"] else parts
    return bool(parts and HANDOFF_SID.fullmatch(parts[0]))


def with_note(text: str, note: str) -> str:
    """The owner's whole text, then the files note."""
    text = text.strip()
    return (text or ONLY_FILES) + "\n\n" + note if note else text


def forwarded_text(ev: Dict[str, Any]) -> str:
    """The messages the owner forwarded into the DM (Slack «Reenviar» puts them in attachments)."""
    parts = []
    for a in ev.get("attachments") or []:
        if not (a.get("is_share") or a.get("is_msg_unfurl") or a.get("from_url")):
            continue
        body = (a.get("text") or a.get("fallback") or "").strip()
        if not body:
            continue
        who = a.get("author_name") or a.get("author_subname") or "alguien"
        where = (" en #" + a["channel_name"]) if a.get("channel_name") else ""
        link = a.get("from_url") or ""
        parts.append("Mensaje reenviado de %s%s%s: «%s»" % (who, where, (" (" + link + ")") if link else "",
                                                          body[:3000]))
    return "\n\n".join(parts)


def outcome_line(r: Dict[str, Any]) -> str:
    res = r.get("result") or {}
    st = r["status"]
    if st == "chosen":
        what = "el dueño eligió «%s»" % res.get("option")
    elif st == "sent":
        what = "enviado %s" % (res.get("permalink") or "")
    elif st == "revise" and res.get("via") == "next":
        # New work, not a change of the card: --replaces would close the report and lose the approval of the step.
        what = "el dueño inició tu seguimiento: %s. Hazlo ahora; para un paso en la laptop usa --approved %s:next" % (
            res.get("instructions") or "", r["id"])
    elif st == "revise":
        what = "pide cambios: %s. Escribe una tarjeta nueva con --replaces %s" % (
            res.get("instructions") or "", r["id"])
    elif st == "answered":
        parts = ["%s = %s" % (q["key"], (res.get("answers", {}).get(q["key"]) or {}).get("text", "(sin respuesta)"))
                 for q in r.get("options") or []]
        what = "; ".join(parts) + (("; nota: " + res["note"]) if res.get("note") else "")
    else:
        what = st
    return "Polar: tarjeta %s «%s» → %s" % (r["id"], r["title"], what.strip())


PLAN_KEYS = ("now", "running", "later", "done", "drop")
ITEM_FIELDS = {"i", "title", "reason", "session", "label", "checked", "where"}
WHERE_VALUES = ("laptop", "server")


def validate_plan(raw: Any, n: int) -> Dict[str, Any]:
    """Check a plan and return it clean (texts clipped). Raise ValueError with a clear message."""
    if not isinstance(raw, dict):
        raise ValueError("plan must be a JSON object")
    extra = set(raw) - {"summary", "groups"}
    if extra:
        raise ValueError("unknown plan field(s): %s" % ", ".join(sorted(extra)))
    if not isinstance(raw.get("groups"), list):
        raise ValueError("plan needs a `groups` list")
    summary = raw.get("summary") or ""
    if not isinstance(summary, str):
        raise ValueError("`summary` must be text")
    groups: List[Dict[str, Any]] = []
    seen: List[int] = []
    for g in raw["groups"]:
        if not isinstance(g, dict) or set(g) - {"key", "items"}:
            raise ValueError("each group needs only `key` and `items`")
        if g.get("key") not in PLAN_KEYS:
            raise ValueError("unknown group key %r; use one of %s" % (g.get("key"), ", ".join(PLAN_KEYS)))
        if not isinstance(g.get("items"), list):
            raise ValueError("group %s needs an `items` list" % g["key"])
        items = []
        for it in g["items"]:
            if not isinstance(it, dict) or set(it) - ITEM_FIELDS:
                raise ValueError("unknown item field(s) in group %s: %s" % (
                    g["key"], ", ".join(sorted(set(it) - ITEM_FIELDS)) if isinstance(it, dict) else "not an object"))
            i = it.get("i")
            if isinstance(i, bool) or not isinstance(i, int) or not 0 <= i < n:
                raise ValueError("item index %r is not in 0..%d" % (i, n - 1))
            if not isinstance(it.get("title"), str) or not it["title"].strip():
                raise ValueError("item %d needs a `title`" % i)
            for f in ("reason", "session", "label"):
                if not isinstance(it.get(f, ""), str):
                    raise ValueError("item %d: `%s` must be text" % (i, f))
            if it.get("where") not in (None, *WHERE_VALUES):
                raise ValueError("item %d: `where` must be laptop or server" % i)
            seen.append(i)
            items.append({"i": i, "where": it.get("where"), "title": blocks.clip(" ".join(it["title"].split()), TITLE_MAX),
                          "reason": blocks.clip(" ".join((it.get("reason") or "").split()), 140),
                          "session": (it.get("session") or "").strip(),
                          "label": blocks.clip(" ".join((it.get("label") or "").split()), 80),
                          "checked": bool(it.get("checked"))})
        groups.append({"key": g["key"], "items": items})
    dup = sorted({i for i in seen if seen.count(i) > 1})
    if dup:
        raise ValueError("item index appears more than once: %s" % ", ".join(map(str, dup)))
    missing = [i for i in range(n) if i not in seen]
    if missing:
        raise ValueError("item index missing from the plan: %s" % ", ".join(map(str, missing)))
    return {"summary": blocks.clip(" ".join(summary.split()), 300), "groups": groups}


def public_task(t: Dict[str, Any]) -> Dict[str, Any]:
    keys = ("id", "title", "status", "host", "tmux", "session_id", "thread_ts", "channel",
            "created_at", "started_at", "finished_at", "tier", "effort", "place_by", "place_why")
    d = {k: t.get(k) for k in keys}
    d["activity_at"] = t.get("updated_at")
    return d


def public_triage(t: Dict[str, Any]) -> Dict[str, Any]:
    return {k: t.get(k) for k in ("id", "text", "title", "thread_ts", "channel", "created_at")}


def public_route(t: Dict[str, Any]) -> Dict[str, Any]:
    return {k: t.get(k) for k in ("id", "text", "thread_ts", "channel", "match_session", "match_label",
                                  "match_reason", "created_at")}


PARKED_LINE = "🅿️ En pausa. Se reanuda cuando llegue su espera."


def bus_state(row: Dict[str, Any]) -> str:
    """live, parked or closed. The `state` key when the row has it (sessions --json); `agent-bus session <id>` has
    none, so derive it: parked wins over closed."""
    st = row.get("state")
    if st in ("live", "parked", "closed"):
        return st
    if row.get("parked_at"):
        return "parked"
    if row.get("ended_at"):
        return "closed"
    return "live"


def parse_iso(v: Any) -> Optional[float]:
    if isinstance(v, (int, float)):
        return float(v)
    try:
        d = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
    except ValueError:
        return None
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.timestamp()


def canonical_session(rows: Dict[str, Dict[str, Any]], sid: Optional[str]) -> Optional[str]:
    """The bus key of `sid`: the exact key, or the one key that starts with `sid` (at least 8 chars), else None."""
    if not sid:
        return None
    if sid in rows:
        return sid
    if len(sid) < 8:
        return None
    hits = [k for k in rows if str(k).startswith(sid)]
    return hits[0] if len(hits) == 1 else None


def resolve_session(rows: Dict[str, Dict[str, Any]], sid: Optional[str]) -> Optional[Dict[str, Any]]:
    """The newest successor of session `sid` (a handoff or a wake makes a new row with handoff_from = the old id),
    or the row itself, or None when the bus does not know it."""
    sid = canonical_session(rows, sid)
    if not sid:
        return None
    kids: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows.values():
        if r.get("handoff_from"):
            kids.setdefault(str(r["handoff_from"]), []).append(r)
    cur, seen = rows[sid], {sid}
    while True:
        nxt = [r for r in kids.get(str(cur["session_id"]), []) if str(r["session_id"]) not in seen]
        if not nxt:
            return cur
        cur = max(nxt, key=lambda r: ({"live": 2, "parked": 1}.get(bus_state(r), 0), str(r.get("last_seen") or "")))
        seen.add(str(cur["session_id"]))


def is_leader(t: Dict[str, Any]) -> bool:
    return str(t.get("msg_ts") or "").startswith(LEADER_MARK)


def server_tmux(row: Dict[str, Any]) -> bool:
    return row.get("host") == SERVER_HOST and str(row.get("tmux") or "").startswith("task-")


def _epoch(iso: str) -> float:
    try:
        return calendar.timegm(time.strptime(iso, "%Y-%m-%dT%H:%M:%SZ"))
    except (TypeError, ValueError):
        return 0.0


def public_steer(s: Dict[str, Any]) -> Dict[str, Any]:
    return {k: s.get(k) for k in ("id", "text", "status", "target_tab", "target_task", "requester",
                                  "channel", "thread_ts", "created_at")}


def _code(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    try:
        code = resp["error"] if resp is not None else None
    except (KeyError, TypeError):
        code = None
    return str(code or type(exc).__name__)[:80]
