# -*- coding: utf-8 -*-
"""DS1（声明是 0.96 寸 OLED I2C 模块）在元器件库里到底被解析成了什么。

已知事实（离线取证）：
  PCB 上 DS1 = { dev:"LED", lcsc:"C9900015665", footprint:"SIP-2P", 焊盘 2 个且都无网络 }
  而 BOM 声明 = { value:"SSD1306-0.96", part:"0.96 寸 OLED I2C", package:"MODULE", kind:"module" }

代码链路（backends.py resolveDevice 四段式）在 DS1 上逐段跳过：
  1) lcsc 为空 -> 跳过
  2) 料号为空 -> 跳过
  3) value+package：expectPkg('MODULE') 返回 []（第 386 行把 MODULE 列为"不做封装过滤"），
     于是 fpOk 恒真，valOk(strict) 要求 Value 精确等于 "SSD1306-0.96" -> 大概率 0 命中
  4) 关键词兜底：pickBest(arr, kw, 'MODULE') 里 `if (want)` 对 [] 是 truthy，
     第三档 `for (x of arr) if (fpHas(x)) return x` 因 fpOk 恒真 -> **直接返回搜索结果第一条**，
     并标 pkgOk:true（伪装成"封装匹配"）。

本探针只读，回答三问：
  1. 库里搜 SSD1306 / OLED / 0.96 各命中什么？C9900015665 到底是什么件？
  2. 有没有真实的 4 脚 OLED 模块（有 C 编号、有 Value、封装可读）？
  3. 当前 pickBest 逻辑在真实搜索结果上会选哪一条（复现"选中 LED"）？

用法：python tools/pcb_probe/2026-12-11_2150_DS1模块取件真值.py
"""
import json
import sys
from pathlib import Path

ROOT = Path("D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, str(ROOT))
from wishcast.backends import LcedaBackend  # noqa: E402

PROJECT_UUID = "135a3eeb41c64e9bb172ec3a23800ded"
PCB_UUID = "cbf438900cf709e7"
OUT_DIR = Path("D:/ai_work/tmp/pcb_probe")

CODE = r"""
const out = { queries: {}, lcscProbe: null };
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

let opened = false;
for (let a = 0; a < 5 && !opened; a++) {
  try { await eda.dmt_Project.openProject(%PROJECT%); } catch (e) {}
  for (let i = 0; i < 10; i++) {
    try { if (await eda.dmt_Project.waitForReady()) { opened = true; break; } } catch (e) {}
    await sleep(800);
  }
}
out.opened = opened;
if (!opened) { out.error = '工程未打开'; return out; }

let libUuid = null;
try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); } catch (e) { out.libErr = errStr(e); }
out.libUuid = libUuid;

// ---- 与产品同款的属性读取（devProps 的副本，探针不自创口径）----
const devProps = (x) => {
  const op = (x && x.otherProperty) || {};
  return {
    lcsc: x.supplierId || op['Supplier Part'] || null,
    val: op['Value'] || null,
    fp: op['Supplier Footprint'] || x.footprintName || '',
    cls: op['JLCPCB Part Class'] || null,
    name: x.name || null,
    pins: x.pinCount || x.pinNum || null,
  };
};

const search = async (kw, size, pages) => {
  const all = [];
  for (let pg = 1; pg <= (pages || 1); pg++) {
    try {
      const r = peelVal(await eda.lib_Device.search(kw, libUuid, undefined, undefined, size || 20, pg));
      const arr = Array.isArray(r) ? r : (r && r.list) || [];
      if (!arr.length) break;
      all.push(...arr);
    } catch (e) { return { err: errStr(e), got: all }; }
  }
  return all;
};

const run = async (kw) => {
  const arr = await search(kw, 20, 2);
  if (!Array.isArray(arr)) return { err: arr.err, n: 0 };
  const rows = arr.slice(0, 12).map((x, i) => { const p = devProps(x); p.idx = i; return p; });
  return { n: arr.length, first12: rows };
};

out.queries['SSD1306'] = await run('SSD1306');
out.queries['OLED'] = await run('OLED');
out.queries['0.96'] = await run('0.96');
out.queries['0.96 寸 OLED I2C'] = await run('0.96 寸 OLED I2C');
out.queries['OLED I2C'] = await run('OLED I2C');

// ---- 现有产品逻辑在 "0.96 寸 OLED I2C" 上会选谁 ----
const PKG_ALIAS = { 'CD54': ['5X5'], 'CD75': ['7X7'], 'CD43': ['4X4'] };
const normCode = (s) => String(s || '').toUpperCase().replace(/[\s\-_]/g, '');
const expectPkg = (p) => {
  const raw = String(p || '').toUpperCase();
  if (['', 'THT', 'SMD', 'MODULE'].indexOf(raw) >= 0) return [];
  return [normCode(raw)].concat(PKG_ALIAS[raw] || []).map(normCode);
};
const fpOk = (props, wants) => {
  if (!wants || !wants.length) return true;
  const fp = normCode(props.fp);
  return wants.some((w) => w && fp.indexOf(w) >= 0);
};
const pickBest = (arr, key, pkg) => {
  const k = String(key).toUpperCase();
  const want = expectPkg(pkg);
  const nameOf = (x) => String(x.name || '').toUpperCase();
  const fpHas = (x) => fpOk(devProps(x), want);
  if (want) {
    for (const x of arr) { if (nameOf(x) === k && fpHas(x)) return { dev: x, why: 'name-eq+pkg' }; }
    for (const x of arr) { if (nameOf(x).indexOf(k) === 0 && fpHas(x)) return { dev: x, why: 'name-prefix+pkg' }; }
    for (const x of arr) { if (fpHas(x)) return { dev: x, why: 'ANY(first with fpOk)' }; }
  }
  for (const x of arr) { if (nameOf(x) === k) return { dev: x, why: 'name-eq' }; }
  for (const x of arr) { if (nameOf(x).indexOf(k) === 0) return { dev: x, why: 'name-prefix' }; }
  return { dev: arr[0], why: 'fallback-first' };
};

for (const kw of ['0.96 寸 OLED I2C', '0.96 寸 OLED', 'SSD1306']) {
  const arr = await search(kw, 20, 2);
  if (!Array.isArray(arr) || !arr.length) { out['pick_' + kw] = { n: 0 }; continue; }
  const pk = pickBest(arr, kw, 'MODULE');
  out['pick_' + kw] = { n: arr.length, why: pk.why, chosen: devProps(pk.dev) };
}

// ---- C9900015665 到底是什么 ----
try {
  const r = peelVal(await eda.lib_Device.getByLcscIds(['C9900015665'], libUuid, true));
  const arr = Array.isArray(r) ? r : (r && (r.list || r.devices)) || [];
  out.lcscProbe = { n: arr.length, props: arr.length ? devProps(arr[0]) : null };
} catch (e) { out.lcscProbe = { err: errStr(e) }; }

return out;
"""


def main():
    code = (CODE
            .replace("%PROJECT%", json.dumps(PROJECT_UUID))
            .replace("%PCB%", json.dumps(PCB_UUID)))
    be = LcedaBackend()
    sid = be.open_session(headless=True)
    try:
        res = be.invoke(sid, code, timeout=300)
    finally:
        be.close_session(sid)
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    dst = OUT_DIR / "2026-12-11_2150_DS1模块取件真值.json"
    dst.write_text(json.dumps(res, ensure_ascii=False, indent=1), encoding="utf-8")

    if not res or not res.get("opened"):
        print("工程未打开:", json.dumps(res, ensure_ascii=False)[:300])
        return

    print(f"lib={res.get('libUuid')}")
    for kw, q in (res.get("queries") or {}).items():
        if q.get("err"):
            print(f"\n[{kw}] 搜索失败: {q['err']}")
            continue
        print(f"\n[{kw}] 命中 {q.get('n')} 条，前 {len(q.get('first12') or [])}:")
        for x in (q.get("first12") or []):
            print(f"  #{x['idx']:<2} {str(x['name'])[:34]:<34} {str(x['lcsc'] or '—'):<12} "
                  f"fp={str(x['fp'])[:16]:<16} val={str(x['val'])[:18]:<18} cls={x['cls']}")

    print("\n=== 现有 pickBest 会选谁（pkg=MODULE）")
    for kw in ('0.96 寸 OLED I2C', '0.96 寸 OLED', 'SSD1306'):
        p = res.get("pick_" + kw) or {}
        if not p.get("n"):
            print(f"  [{kw}] 0 命中")
            continue
        c = p.get("chosen") or {}
        print(f"  [{kw}] n={p['n']} 命中方式={p['why']}")
        print(f"        -> {c.get('name')} | {c.get('lcsc')} | fp={c.get('fp')} | val={c.get('val')}")

    print("\n=== C9900015665 回查")
    print(" ", json.dumps(res.get("lcscProbe"), ensure_ascii=False))
    print(f"\n结果已存 {dst}")


if __name__ == "__main__":
    main()
