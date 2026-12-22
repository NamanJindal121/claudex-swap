"""Retake the README's screenshots: ``uv run python scripts/screenshots.py``

Runs this checkout's cswap in an empty home with example accounts, answers its
requests itself, and has xterm.js draw the terminal output in headless Chrome.
Linux only, because on macOS cswap would save the example logins in the real
Keychain. Needs the DejaVu Sans Mono font and Chrome or Chromium ($CHROME names
another path).
"""

import base64, io, json, os, pty, select, shutil, signal, subprocess, sys, tempfile, termios, time
import urllib.error, urllib.request, urllib.response
from datetime import datetime, timedelta, timezone
from pathlib import Path

ASSETS = Path(__file__).resolve().parents[1] / "assets"
XTERM = "https://cdn.jsdelivr.net/npm/@xterm/xterm@6.0.0/"
SCRIPT_HASH = "sha384-f/1U6Z9wM4D71a5eRXEZnyOTMOvjqxr2XLwh+Go1OvIl3L3tOcvUrzudnhbECwl4"
STYLE_HASH = "sha384-n2n7twoohnW+d3myBKaUgl7DSiwidw6MkQy9oesGzkPpMjejKRR3XlnD+5yCdtBD"
COLUMNS, FONT_SIZE, PADDING, BACKGROUND = 88, 15, 18, "#141414"  # cswap's own dark background

WORK, HOME = "sam.rivera@example.com", "sam@example.org"
MAX = {"organization_type": "claude_max", "rate_limit_tier": "default_claude_max_5x"}
PRO = {"organization_type": "claude_pro", "rate_limit_tier": "default_claude_ai"}


def account(alias, email, plan, five_hour, seven_day, **more):
    """A window is its percentage and the minutes to its reset. ``later`` is the
    status of every check after the first."""
    return {"alias": alias, "email": email, "plan": plan, "5h": five_hour, "7d": seven_day, **more}


CLAUDE = [account("work", WORK, MAX, (83, 74), (57, 3905)), account("personal", HOME, PRO, (12, 208), (34, 7315))]
CODEX = [account("personal", HOME, "plus", (6, 262), (21, 8130)), account("work", WORK, "pro", (91, 137), (68, 2475))]
# file name: command, rows, Claude accounts (the first is active), Codex accounts (the last is)
PICTURES = {
    "claudex-swap-list.png": ("list", 17, CLAUDE, CODEX[1:]),
    "tui-watch.png": ("watch", 25, CLAUDE, CODEX),
    "tui-auto.png": ("tui", 30, CLAUDE, CODEX),
    "cswap-list.png": ("list", 23, [
        account("work", WORK, MAX, (37, 151), (62, 3905), model=("Fable", 88, 3905)),
        account("personal", HOME, PRO, (24, 96), (45, 7315), later=503),
    ], [
        account("personal", HOME, "plus", (6, 262), (21, 8130), later=401),
        account("work", WORK, "pro", (72, 48), (31, 6480)),
    ]),
}


def reply(picture, later, request):
    """What Anthropic and OpenAI would answer."""
    _, _, claude, codex = PICTURES[picture]
    url = getattr(request, "full_url", request)
    if url == "https://auth.openai.com/oauth/token":
        raise urllib.error.HTTPError(url, 400, "", {}, io.BytesIO(b'{"error": "invalid_grant"}'))
    sent = {**request.headers, **request.unredirected_hdrs} if url != request else {}
    service, _, alias = (sent.get("Chatgpt-account-id") or sent.get("Authorization", "")[7:]).partition("-")
    a = next((a for a in {"claude": claude, "codex": codex}.get(service, ()) if a["alias"] == alias), None)
    if a is None:
        raise urllib.error.URLError("not answered")
    if url.endswith("usage") and later and "later" in a:
        raise urllib.error.HTTPError(url, a["later"], "", {}, io.BytesIO())
    reset = lambda minutes: datetime.now(timezone.utc) + timedelta(minutes=minutes)
    if service == "codex":
        window = lambda key, seconds: {"used_percent": a[key][0], "limit_window_seconds": seconds,
                                       "reset_at": int(reset(a[key][1]).timestamp())}
        return {"plan_type": a["plan"], "rate_limit": {"primary_window": window("5h", 18000),
                                                       "secondary_window": window("7d", 604800)}}
    if url.endswith("profile"):
        return {"account": {"uuid": alias, "email": a["email"]},
                "organization": {"uuid": "org-" + alias, "subscription_status": "active", **a["plan"]}}
    limits = []
    if "model" in a:
        name, percent, minutes = a["model"]
        limits = [{"kind": "weekly_scoped", "percent": percent, "resets_at": reset(minutes).isoformat(),
                   "scope": {"model": {"display_name": name}}}]
    window = lambda key: {"utilization": a[key][0], "resets_at": reset(a[key][1]).isoformat()}
    return {"five_hour": window("5h"), "seven_day": window("7d"), "limits": limits}


def run_cswap(picture, later, *args):
    def open_(self, request, data=None, timeout=None):
        body = json.dumps(reply(picture, later == "later", request)).encode()
        return urllib.response.addinfourl(io.BytesIO(body), {}, "", 200)

    urllib.request.OpenerDirector.open = open_
    from claude_swap.cli import main

    sys.argv = ["cswap", *args]
    sys.exit(main())


def cswap(home, picture, *args, later=""):
    command = [sys.executable, __file__, picture, later, *args]
    env = {"HOME": str(home), "PATH": "/usr/bin:/bin", "LANG": "C.UTF-8", "TERM": "xterm-256color", "COLORTERM": "truecolor"}
    return command, env


def quietly(home, picture, *args):
    command, env = cswap(home, picture, *args)
    subprocess.run(command, env=env, cwd=home, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30)


def sign_in(home, picture):
    """Save the example accounts with ``cswap add`` and read their usage once."""
    _, _, claude, codex = PICTURES[picture]
    (home / ".claude").mkdir()
    (home / ".codex").mkdir()
    for a in claude:
        tokens = {"accessToken": "claude-" + a["alias"], "refreshToken": "example-" + a["alias"], "scopes": ["user:inference", "user:profile"],
                  "expiresAt": int((time.time() + 86400) * 1000)}
        (home / ".claude/.credentials.json").write_text(json.dumps({"claudeAiOauth": tokens}))
        (home / ".claude.json").write_text(json.dumps({"oauthAccount": {
            "accountUuid": a["alias"], "emailAddress": a["email"], "organizationUuid": "org-" + a["alias"]}}))
        quietly(home, picture, "add", "--alias", a["alias"])
    quietly(home, picture, "switch", "1")
    live, index = home / ".codex/auth.json", home / ".codex/.cswap/accounts.json"
    for a in codex:
        if index.exists():  # the login in use so far becomes a saved one, as in a switch
            live.rename(index.parent / json.loads(index.read_text())[-1]["uid"] / "auth.json")
        claims = {"email": a["email"], "exp": int(time.time()) + 86400,
                  "https://api.openai.com/auth": {"chatgpt_user_id": a["alias"]}}
        token = "e30." + base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=") + ".example"
        live.write_text(json.dumps({"auth_mode": "chatgpt", "tokens": {
            "id_token": token, "access_token": token, "refresh_token": "example", "account_id": "codex-" + a["alias"]}}))
        quietly(home, picture, "codex", "add", "--alias", a["alias"])
    quietly(home, picture, "list")


def let_time_pass(home, minutes):
    for store in (home / ".local/share/claude-swap/cache/usage.json", home / ".codex/.cswap/usage.json"):
        usage = json.loads(store.read_text())
        for row in usage["accounts"].values():
            for key in ("fetchedAt", "lastAttemptAt", "nextPollAt"):
                if row.get(key):
                    row[key] -= minutes * 60
        store.write_text(json.dumps(usage))


def record(home, picture):
    """The bytes cswap writes to a terminal, up to its end or for 8 seconds."""
    command, rows, _, _ = PICTURES[picture]
    argv, env = cswap(home, picture, command, later="later")
    pid, terminal = pty.fork()
    if pid == 0:
        termios.tcsetwinsize(0, (rows, COLUMNS))
        os.chdir(home)
        os.execve(argv[0], argv, env)
    written, end = b"", time.monotonic() + 8
    keys = {"tui": b"g"}.get(command, b"")  # the dashboard's key for the auto-switch screen
    while (left := end - time.monotonic()) > 0:
        if keys and left < 5:
            os.write(terminal, keys)
            keys = b""
        if select.select([terminal], [], [], left)[0]:
            try:
                written += os.read(terminal, 65536)
            except OSError:  # it has ended
                break
    os.kill(pid, signal.SIGTERM)
    os.waitpid(pid, 0)
    return written if command in ("watch", "tui") else f"\x1b[1;32m$\x1b[0m cswap {command}\r\n".encode() + written


def draw(written, rows, png, folder):
    page, size = folder / "page.html", f"{int(COLUMNS * FONT_SIZE * 0.6021 + 2 * PADDING + 1)},{rows * 18 + 2 * PADDING}"
    page.write_text(f"""<!doctype html><meta charset="utf-8">
<link rel="stylesheet" href="{XTERM}css/xterm.css" integrity="{STYLE_HASH}" crossorigin="anonymous">
<style>body {{ margin: {PADDING}px; background: {BACKGROUND} }} .xterm-viewport {{ overflow: hidden !important }}</style>
<div id="terminal"></div><script src="{XTERM}lib/xterm.js" integrity="{SCRIPT_HASH}" crossorigin="anonymous"></script><script>
const terminal = new Terminal({{ cols: {COLUMNS}, rows: {rows}, fontFamily: "DejaVu Sans Mono", fontSize: {FONT_SIZE}, scrollback: 0,
  cursorInactiveStyle: "none", theme: {{ background: "{BACKGROUND}", foreground: "#d4d4d4" }} }});
terminal.open(document.getElementById("terminal"));
terminal.write(Uint8Array.from(atob("{base64.b64encode(written).decode()}"), c => c.charCodeAt(0)));
</script>""")
    names = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")
    chrome = os.environ.get("CHROME") or next(filter(None, map(shutil.which, names)), None) or sys.exit("Chrome not found. Set $CHROME.")
    subprocess.run([chrome, "--headless", "--hide-scrollbars", "--force-device-scale-factor=2", f"--window-size={size}",
                    "--virtual-time-budget=5000", f"--screenshot={png}", page.as_uri()], check=True, capture_output=True, timeout=60)


def main():
    if sys.platform != "linux":
        sys.exit("Linux only: elsewhere cswap would save the example logins outside the empty home.")
    for picture, (_, rows, _, _) in PICTURES.items():
        with tempfile.TemporaryDirectory() as folder:
            home = Path(folder, "home")
            home.mkdir()
            sign_in(home, picture)
            let_time_pass(home, 23)
            draw(record(home, picture), rows, ASSETS / picture, Path(folder))
        print("assets/" + picture)


if __name__ == "__main__":
    run_cswap(*sys.argv[1:]) if len(sys.argv) > 1 else main()
