# -*- coding: utf-8 -*-
"""按工程 UUID 导出 .epro2（嘉立创EDA专业版工程包）。

API：sys_FileManager.getProjectFileByProjectUuid(uuid, fileName?, password?, fileType?)
注意：需客户端启用「工程管理 > 下载工程」权限，无权限会 throw Error。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = sys.argv[1] if len(sys.argv) > 1 else "8bbad309eea84c2988b0fecb8d68a8a6"
OUT = sys.argv[2] if len(sys.argv) > 2 else "D:/ai_work/tmp/pcb_stage_e2e/usb_uart_ch340.epro2"

CODE = r"""
const out = {};
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 300);
try {
  const f = peelVal(await eda.sys_FileManager.getProjectFileByProjectUuid(
    %UUID%, %NAME%, undefined, 'epro2'));
  if (!f) { out.error = 'getProjectFileByProjectUuid 返回空（未打开工程或数据失败）'; return out; }
  const saved = peelVal(await eda.sys_FileSystem.saveFileToFileSystem(%OUT%, f)) || false;
  out.file = { name: f.name, size: f.size };
  out.saved = saved;
} catch (e) { out.error = errStr(e); }
return out;
""".replace("%UUID%", json.dumps(PROJECT_UUID)).replace(
    "%NAME%", json.dumps(Path(OUT).stem)).replace("%OUT%", json.dumps(Path(OUT).as_posix()))


def main() -> int:
    b = LcedaBackend()
    sid = b.open_session(headless=True)
    try:
        res = b.invoke(sid, CODE, timeout=180)
    finally:
        b.close_session(sid)
    print(json.dumps(res, ensure_ascii=False, indent=1))
    p = Path(OUT)
    print("落盘:", p, "存在:", p.exists(), ("大小: " + str(p.stat().st_size)) if p.exists() else "")
    return 0 if res.get("saved") and p.exists() else 1


if __name__ == "__main__":
    raise SystemExit(main())
