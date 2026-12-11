"""登录态复探：延时重试 + 运行模式 + 可能的账号入口。"""
import json, sys, time
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from wishcast.backends import LcedaBackend

JS = """
const r = { tries: [] };
function snap(tag) {
  let u = null, e = null;
  try { u = eda.sys_Environment.getUserInfo(); } catch (err) { e = String(err); }
  r.tries.push({ tag: tag, user: u === undefined ? "undefined" : u, err: e });
}
snap("immediate");
try { r.isOnline = eda.sys_Environment.isOnlineMode(); } catch(e) { r.onlineErr = String(e); }
try { r.isHalfOffline = eda.sys_Environment.isHalfOfflineMode(); } catch(e) {}
try { r.isOffline = eda.sys_Environment.isOfflineMode(); } catch(e) {}
try { r.isClient = eda.sys_Environment.isClient(); } catch(e) {}
try { r.ver = eda.sys_Environment.getEditorCurrentVersion(); } catch(e) {}
const wait = (ms) => new Promise(res => setTimeout(res, ms));
await wait(1500); snap("t+1.5s");
await wait(3000); snap("t+4.5s");
try { r.sysKeys = Object.keys(eda.sys_Environment).filter(k => /user|login|account|auth|team/i.test(k)); } catch(e) {}
try { r.team = eda.dmt_Team ? Object.keys(eda.dmt_Team) : null; } catch(e) {}
return r;
"""
b = LcedaBackend()
sid = b.open_session(headless=True)
try:
    v = b.invoke(sid, JS, timeout=90)
    print(json.dumps(v, ensure_ascii=False, indent=2))
finally:
    b.close_session(sid)
