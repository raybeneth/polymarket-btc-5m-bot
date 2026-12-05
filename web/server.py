"""
Web dashboard server — serves a monitoring UI and pushes real-time data via WebSocket.

Uses aiohttp (already a project dependency) for both HTTP and WebSocket.
Runs alongside the bot's main loop in the same event loop.
"""
import asyncio
import json
import logging
import re
import os
import queue
import threading
import time
from collections import deque
from pathlib import Path

from aiohttp import web
from web.health import HealthMonitor

log = logging.getLogger(__name__)

_WEB_PORT = int(os.getenv("WEB_PORT", "8080"))
_STATIC_DIR = Path(__file__).parent / "static"
# _OPT_DIR = Path(__file__).parent.parent / "docs" / "optimizations"  # see below
# Polymarket account avatar shown in the dashboard header — a static file in the
# repo root. Resolved from __file__, NOT the cwd: in Docker the process runs with
# WORKDIR=/data while the code lives in /app, so a relative path would miss.
_AVATAR_FILE = Path(__file__).parent.parent / "pol-profile-pic.png"
_MAX_LOG_LINES = 200

# ─────────────────────────────────────────────
# Shared state (written by bot, read by web handlers)
# ─────────────────────────────────────────────

_state: dict = {}
_health_monitor = HealthMonitor()
_log_buffer: deque = deque(maxlen=_MAX_LOG_LINES)
_ws_clients: set[web.WebSocketResponse] = set()

# Password-gated pause switch for new trade entries — main.py's evaluate_market()
# checks is_trading_paused() and skips opening new positions while true. Existing
# open positions are unaffected: value exits/risk exits/reconciliation keep running
# regardless, since those manage risk already taken on, not new entries.
_trading_paused: bool = False


def is_trading_paused() -> bool:
    return _trading_paused

# Log lines are persisted to SQLite off the hot path: emit() enqueues here and a
# daemon thread drains it, so a slow/unavailable DB never blocks the event loop
# or the logging caller.
_log_db_queue: "queue.Queue[tuple[float, str]]" = queue.Queue()
_log_writer_started = False


def update_state(data: dict) -> None:
    """Called by main loop every cycle to update the shared state."""
    global _state
    _state = data


def add_log_line(line: str) -> None:
    """Called by WebLogHandler to buffer log lines."""
    _log_buffer.append(line)


def preload_logs(lines: list[str]) -> None:
    """
    Seed the in-memory buffer with historical log lines loaded from SQLite on
    startup. Prepended ahead of any live lines already emitted this run so the
    dashboard shows a continuous history across restarts.
    """
    global _log_buffer
    from utils.logger import TRADING_EVENTS
    pattern = re.compile(r"^\d{2}:\d{2}:\d{2}  \[[IWEC]\] \[(\w+)\] ")
    filtered = [line for line in lines
                if (match := pattern.match(line)) and match.group(1) in TRADING_EVENTS]
    _log_buffer = deque(filtered + list(_log_buffer), maxlen=_MAX_LOG_LINES)


def _log_writer_loop() -> None:
    """Daemon thread: persist queued log lines to SQLite, pruning periodically."""
    from storage import db
    n = 0
    while True:
        ts, line = _log_db_queue.get()
        try:
            db.insert_log(ts, line)
            n += 1
            if n % 200 == 0:
                db.prune_logs(5000)
        except Exception:
            pass  # never let a DB hiccup kill the log writer
        finally:
            _log_db_queue.task_done()


def _start_log_writer() -> None:
    global _log_writer_started
    if _log_writer_started:
        return
    _log_writer_started = True
    threading.Thread(target=_log_writer_loop, name="log_db_writer", daemon=True).start()


def _get_snapshot() -> dict:
    """Build a full JSON-serialisable snapshot for clients."""
    snapshot = dict(_state)
    snapshot["logs"] = list(_log_buffer)
    snapshot["api_health"] = _health_monitor.results
    return snapshot


# ─────────────────────────────────────────────
# HTTP / WebSocket handlers
# ─────────────────────────────────────────────

async def _handle_index(request: web.Request) -> web.FileResponse:
    return web.FileResponse(_STATIC_DIR / "index.html")


async def _handle_avatar(request: web.Request):
    """Serve the header avatar (pol-profile-pic.png in the repo root).

    A single explicit route rather than exposing the repo root as a static dir —
    that would serve .env, config.py and everything else. 404 when the file is
    absent; the frontend's onerror then hides the <img>, so a missing avatar is
    a non-event rather than a broken image.
    """
    if not _AVATAR_FILE.is_file():
        return web.Response(status=404, text="avatar not found")

    # Content-Type from the file's MAGIC BYTES, not its extension. Avatars saved
    # straight off polymarket.com are frequently WebP even when the filename says
    # .png — FileResponse would then declare image/png for WebP bytes. Browsers
    # usually sniff past that, but relying on sniffing is needless fragility.
    head = _AVATAR_FILE.open("rb").read(12)
    if head[:8] == b"\x89PNG\r\n\x1a\n":
        ctype = "image/png"
    elif head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        ctype = "image/webp"
    elif head[:3] == b"\xff\xd8\xff":
        ctype = "image/jpeg"
    elif head[:6] in (b"GIF87a", b"GIF89a"):
        ctype = "image/gif"
    else:
        ctype = "application/octet-stream"

    # Long cache: the file only changes when it's manually replaced, and the
    # dashboard is a long-lived tab that would otherwise re-request it on
    # every reload. Bust it with a ?v= query if you swap the image.
    return web.FileResponse(
        _AVATAR_FILE,
        headers={"Cache-Control": "public, max-age=86400", "Content-Type": ctype},
    )


async def _handle_api_state(request: web.Request) -> web.Response:
    return web.json_response(_get_snapshot())


async def _handle_ai_status(request):
    import config
    from storage import db
    from web import ai_analysis
    rows = await asyncio.to_thread(db._fetchall,
        'SELECT day,mode,status,created_at,updated_at,threshold,model,report,error FROM ai_reports WHERE mode=? ORDER BY created_at DESC LIMIT 14',
        ('paper' if config.PAPER_TRADING else 'live',))
    return web.json_response(dict(enabled=config.AI_ANALYSIS_ENABLED,
        configured=bool(config.AI_ANALYSIS_API_KEY),model=await asyncio.to_thread(ai_analysis.model_id),
        threshold=config.AI_ANALYSIS_LOSS_THRESHOLD,reports=[dict(row) for row in rows]),
        headers={'Cache-Control':'no-store'})




# ── DISABLED 2026-08-01: BTC/USDT candlestick chart module removed ──────────
# Both endpoints below existed solely to feed the dashboard's BTC chart:
#   /api/klines — 5m candle history, polled by the frontend every 60s
#   /api/price  — latest spot price, polled every 700ms to animate the live
#                 candle (it also smoothed the header price, which now updates
#                 from the 2s WebSocket broadcast in render() instead)
# Kept commented rather than deleted so the chart can be restored in one step.
# The BTC price FEED itself is untouched — feeds.btc_price still drives
# market observations and dashboard prices.
#
# async def _handle_api_klines(request: web.Request) -> web.Response:
#     from feeds import btc_price
#     return web.json_response(btc_price.get_klines())
#
#
# async def _handle_api_price(request: web.Request) -> web.Response:
#     """Lightweight endpoint returning only the latest BTC spot price."""
#     from feeds import btc_price
#     return web.json_response({"p": btc_price.get_latest()})


# ── DISABLED 2026-08-01: /api/optimizations ─────────────────────────────────
# Served docs/optimizations/*.md to the dashboard, which auto-popped the newest
# record once per record as a "what's new" notice. The frontend fetch, the modal
# that displayed it, and the marked.js CDN that rendered the markdown are all
# disabled too — nothing consumed this any more. The files under
# docs/optimizations/ are untouched; only the HTTP surface is gone.
#
# async def _handle_api_optimizations(request: web.Request) -> web.Response:
#     items = []
#     if _OPT_DIR.is_dir():
#         for p in sorted(_OPT_DIR.glob("[0-9]*.md")):
#             try:
#                 text = p.read_text(encoding="utf-8")
#             except Exception:
#                 continue
#             num = p.name.split("-", 1)[0]
#             title = p.stem
#             for line in text.splitlines():
#                 if line.startswith("# "):
#                     title = line[2:].strip()
#                     break
#             items.append({"name": p.name, "num": num, "title": title, "markdown": text})
#     return web.json_response(items)


async def _handle_api_strategy_links(request: web.Request) -> web.Response:
    """Other running strategy instances (name + URL) for the dashboard nav menu.
    Configured directly in the strategy_links SQLite table — no admin UI."""
    from storage import db
    loop = asyncio.get_event_loop()
    links = await loop.run_in_executor(None, db.get_strategy_links)
    return web.json_response(links)


async def _handle_api_trading_toggle(request: web.Request) -> web.Response:
    """
    Password-gated pause/resume toggle for new trade entries (see
    _trading_paused above). The password is a fixed value from config,
    compared with hmac.compare_digest to avoid a timing side-channel.
    """
    import hmac
    from config import TRADING_CONTROL_PASSWORD

    global _trading_paused
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"error": "请求格式错误"}, status=400)

    password = str(body.get("password", ""))
    if not TRADING_CONTROL_PASSWORD or not hmac.compare_digest(password, TRADING_CONTROL_PASSWORD):
        return web.json_response({"error": "密码错误"}, status=401)

    _trading_paused = not _trading_paused
    log.info(f"[控制] 交易已{'暂停' if _trading_paused else '恢复'}（网页密码校验通过）")
    return web.json_response({"paused": _trading_paused})


async def _handle_ws(request: web.Request) -> web.WebSocketResponse:
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    _ws_clients.add(ws)
    log.debug(f"WebSocket 客户端已连接 (共{len(_ws_clients)}个)")

    # Send initial snapshot
    try:
        await ws.send_json(_get_snapshot())
    except Exception:
        pass

    # Keep connection alive; the bot loop pushes data via broadcast()
    try:
        async for msg in ws:
            pass  # we don't expect messages from the client
    finally:
        _ws_clients.discard(ws)
        log.debug(f"WebSocket 客户端已断开 (共{len(_ws_clients)}个)")

    return ws


async def broadcast() -> None:
    """Push current state to all connected WebSocket clients."""
    if not _ws_clients:
        return
    data = _get_snapshot()
    dead = set()
    for ws in _ws_clients:
        try:
            await ws.send_json(data)
        except Exception:
            dead.add(ws)
    _ws_clients.difference_update(dead)


# ─────────────────────────────────────────────
# Log handler for web
# ─────────────────────────────────────────────

class WebLogHandler(logging.Handler):
    """Routes log records to the web log buffer."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            from utils.logger import TRADING_EVENTS, _cst_converter
            event = getattr(record, "trading_event", None)
            if event not in TRADING_EVENTS:
                return
            ts = time.strftime("%H:%M:%S", _cst_converter(record.created))
            msg = record.getMessage().strip()
            if not msg:
                return
            level = record.levelname[0]  # I/W/E/C
            # getMessage() drops the traceback; keep at least the exception
            # type + text so dashboard errors aren't just a bare summary line.
            if record.exc_info and record.exc_info[1] is not None:
                exc = record.exc_info[1]
                msg = f"{msg} | {type(exc).__name__}: {exc}"
            line = f"{ts}  [{level}] [{event}] {msg}"
            add_log_line(line)
            # Persist off the hot path — the writer thread does the DB insert.
            try:
                _log_db_queue.put_nowait((record.created, line))
            except Exception:
                pass
        except Exception:
            pass


# ─────────────────────────────────────────────
# Server lifecycle
# ─────────────────────────────────────────────

async def start_web_server() -> None:
    """Start aiohttp web server as a background task in the running event loop."""
    _start_log_writer()  # begin persisting dashboard log lines to SQLite
    app = web.Application()
    from web import ai_analysis
    app.cleanup_ctx.append(ai_analysis.lifecycle)
    app.cleanup_ctx.append(_health_monitor.lifecycle)
    app.router.add_get("/", _handle_index)
    app.router.add_get("/avatar.png", _handle_avatar)
    app.router.add_get("/api/state", _handle_api_state)
    app.router.add_get('/api/ai/status', _handle_ai_status)
    # BTC chart endpoints disabled — see the commented handlers above.
    # app.router.add_get("/api/klines", _handle_api_klines)
    # app.router.add_get("/api/price", _handle_api_price)
    # app.router.add_get("/api/optimizations", _handle_api_optimizations)
    app.router.add_get("/api/strategy_links", _handle_api_strategy_links)
    app.router.add_post("/api/trading/toggle", _handle_api_trading_toggle)
    app.router.add_get("/ws", _handle_ws)
    app.router.add_static("/static/", _STATIC_DIR)

    # access_log=None disables aiohttp's per-request access log — otherwise it
    # prints every HTTP/WS request including the client's User-Agent (browser/
    # device info), which is noise we don't want in the console/bot.log.
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", _WEB_PORT)
    await site.start()
    log.info(f"Web 控制台已运行于 http://localhost:{_WEB_PORT}")
