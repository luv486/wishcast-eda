"""确认 EDA 客户端是否已登录：getUserInfo 是否有 username。"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wishcast.backends import LcedaBackend

b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, """
const r = {};
try { r.user = eda.sys_Environment.getUserInfo() || null; } catch(e) { r.userErr = String(e); }
try { r.sess = eda.sys_Environment.getSessionInfo ? eda.sys_Environment.getSessionInfo() : null; } catch(e) { r.sessErr = String(e); }
return r;
""", timeout=60)
    print(json.dumps(v, ensure_ascii=False, indent=2)[:2000])
finally:
    b.close_session(sid)
