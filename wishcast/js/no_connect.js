/* 悬空脚显式 No-Connect 标记（只标名单判为「允许悬空」的脚）。
 *
 * 为什么需要它：CHECKFLOATPIN 只看"引脚有没有接网络"，不看"这颗脚是不是
 * 按设计就该悬空"。No-Connect 是引脚自身的源数据属性（sch_SourcePin.setNoConnect，
 * EDA ≥ 4.1.116），标上之后 DRC 与人工复核都不会再把"有意不接"误判成漏接。
 *
 * 分工：该不该悬空由 Python 侧 float_allowlist.json 判（策略层，可单测）；
 * 这里只负责落标记 —— 模板不内联布线器/布局器，单独渲染（见 backends._render_nc_js）。
 *
 * 入参 CFG: { base:{projectId,schematicName,pageName},
 *             pins:[{ref, designator, pin, name}] }
 */
const CFG = %CONFIG%;
const out = { stage: 'noConnect', api: null, marked: [], failed: [], drcRawList: null, err: null };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
const peelVal = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const errStr = (e) => String((e && e.message) || e).slice(0, 200);

try {
  const hasSet = !!(eda.sch_SourcePin && typeof eda.sch_SourcePin.setNoConnect === 'function');
  const hasGet = !!(eda.sch_SourcePrimitiveComponent && typeof eda.sch_SourcePrimitiveComponent.get === 'function');
  out.api = { setNoConnect: hasSet, getComponent: hasGet };
  if (!hasSet || !hasGet) {
    out.err = '当前 EDA 版本没有 sch_SourcePin.setNoConnect / sch_SourcePrimitiveComponent.get（需 ≥4.1.116）';
    return out;
  }
  const base = CFG.base || {};
  const byDes = {};   // designator -> 源数据器件详情（同器件多脚只取一次）
  for (const p of (CFG.pins || [])) {
    const des = p.designator || p.ref;
    try {
      if (!byDes[des]) {
        const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
          Object.assign({}, base, { designator: des })));
        byDes[des] = det || null;
      }
      const det = byDes[des];
      if (!det || !det.primitiveId) {
        out.failed.push({ ref: p.ref, pin: p.pin, why: '器件在源数据里找不到' });
        continue;
      }
      const items = det.pins || [];
      // 先按引脚号精确匹配；号对不上再退回引脚名（与 Python 名单的匹配顺序一致）
      let hit = items.find((q) => String(q.pinNumber) === String(p.pin));
      if (!hit && p.name) hit = items.find((q) => String(q.pinName || '') === String(p.name));
      if (!hit || !hit.pinId) {
        out.failed.push({ ref: p.ref, pin: p.pin, why: '引脚在符号里找不到' });
        continue;
      }
      const raw = await eda.sch_SourcePin.setNoConnect(Object.assign({}, base, {
        primitiveId: det.primitiveId, pinId: hit.pinId, noConnect: true,
      }));
      const v = peelVal(raw);
      const okSet = !!((v && v.ok !== false && (v.noConnect === true || v.pinId || v.ok === true)) ||
                       (raw && raw.ok === true && raw.noConnect !== false));
      if (okSet) out.marked.push({ ref: p.ref, pin: p.pin, name: p.name || '', pinId: hit.pinId });
      else out.failed.push({ ref: p.ref, pin: p.pin, why: '结果未确认：' + JSON.stringify(raw).slice(0, 120) });
    } catch (e) {
      out.failed.push({ ref: p.ref, pin: p.pin, why: errStr(e) });
    }
  }
  // 落盘 + 等画布重建，再重跑 DRC，拿到打标之后的真实结果（返回给 Python 分类）
  try { await eda.sch_Document.save(); } catch (e) { out.saveErr = errStr(e); }
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) { out.consistentErr = errStr(e); }
  await sleep(1200);
  try {
    const dr = peelVal(await eda.sch_Drc.check(true, false, true));
    const list = Array.isArray(dr) ? dr : (dr && dr.errors) || [];
    out.drcRawList = list.slice(0, 60);
  } catch (e) { out.drcErr = errStr(e); }
  out.stage = 'done';
} catch (e) { out.err = errStr(e); }
return out;
