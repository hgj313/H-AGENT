# -*- coding: utf-8 -*-
"""列出 policy_analysis 相关进程树（watchdog / 监听子进程）"""
import subprocess
import sys

PS = r'''
Get-CimInstance Win32_Process |
  Where-Object { $_.CommandLine -like '*policy_analysis*' -or $_.Name -eq 'python.exe' } |
  Select-Object ProcessId, ParentProcessId, Name, SessionId, CommandLine |
  ConvertTo-Json -Depth 3
'''

r = subprocess.run(["powershell", "-NoProfile", "-Command", PS],
                   capture_output=True, timeout=60)
raw = r.stdout or b""
for enc in ("utf-8", "gb18030"):
    try:
        out = raw.decode(enc)
        break
    except UnicodeDecodeError:
        continue
else:
    out = raw.decode("gb18030", errors="replace")

import json
try:
    data = json.loads(out.strip() or "[]")
except Exception as e:
    print("JSON 解析失败:", e)
    print(out[:2000])
    sys.exit(1)

if isinstance(data, dict):
    data = [data]

print("%-8s %-8s %-6s %-4s %s" % ("PID", "PPID", "Session", "Name", "CommandLine"))
print("-" * 110)
for p in data:
    cl = (p.get("CommandLine") or "").replace("\n", " ")
    if len(cl) > 78:
        cl = cl[:78] + "..."
    print("%-8s %-8s %-6s %-4s %s" % (
        p.get("ProcessId"), p.get("ParentProcessId"),
        p.get("SessionId"), p.get("Name"), cl))
