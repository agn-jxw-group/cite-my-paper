"""Install (but do not enable) the user's daily service from this checkout.

Run in the login environment that already exports the USTC variables.
Credentials stay on this machine and are never printed.
"""

from datetime import time
import os
from pathlib import Path
import subprocess
from zoneinfo import ZoneInfo

from cite_my_paper.core import load_config

root = Path(__file__).resolve().parents[1]
cfg = load_config(root)
os.umask(0o077)
required = [cfg.llm.api_key_env, cfg.email.username_env, cfg.email.password_env]
missing = [name for name in required if not os.environ.get(name)]
if missing:
    raise SystemExit("Missing environment variable names: " + ", ".join(missing))
ZoneInfo(cfg.schedule.timezone)
time.fromisoformat(cfg.schedule.start_time)
names = required + [
    cfg.mineru.api_key_env,
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
]
lines = []
for name in dict.fromkeys(names):
    value = os.environ.get(name)
    if value is None:
        continue
    if any(c in value for c in ("\n", "\r", "\x00")):
        raise SystemExit("Unsupported newline/NUL in environment variable: " + name)
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    lines.append(name + '="' + escaped + '"')
private = Path.home() / ".config/cite-my-paper"
private.mkdir(parents=True, exist_ok=True, mode=0o700)
private.chmod(0o700)
env = private / "env"
temp = private / "env.tmp"
temp.write_text("\n".join(lines) + "\n")
temp.chmod(0o600)
temp.replace(env)
units = Path.home() / ".config/systemd/user"
units.mkdir(parents=True, exist_ok=True)
service = (
    (root / "deploy/cite-my-paper.service")
    .read_text()
    .replace("/ssd/astrosoft/repository/cite-my-paper", str(root))
)
timer = (
    (root / "deploy/cite-my-paper.timer")
    .read_text()
    .replace("08:00:00 Asia/Shanghai", cfg.schedule.start_time + ":00 " + cfg.schedule.timezone)
)
(units / "cite-my-paper.service").write_text(service)
(units / "cite-my-paper.timer").write_text(timer)
subprocess.run(
    [
        "systemd-analyze",
        "--user",
        "verify",
        str(units / "cite-my-paper.service"),
        str(units / "cite-my-paper.timer"),
    ],
    check=True,
)
subprocess.run(["systemctl", "--user", "daemon-reload"], check=True)
print("Installed service and timer; timer is not enabled yet.")
print("Environment file permissions: 600; credential values not displayed.")
print("Schedule: " + cfg.schedule.start_time + " " + cfg.schedule.timezone)
