// ---- 0) 增量改版：只替换变化元件，未变的元件/导线/符号一律不碰 ----
out.stage = 'replaceComponents';
const kitRefreshGlobal = async () => {
  try { await eda.sch_Document.save(); } catch (e) {}
  try { await eda.sch_Document.waitForAllDocsConsistent(); } catch (e) {}
  await sleep(600);
};
const rev = CFG.revision || {};
const changedRefs = (rev.changedRefs || []).filter((r) => (rev.removedRefs || []).indexOf(r) < 0);
const removedRefs = rev.removedRefs || [];
const affectedNets = {};
for (const n of (rev.affectedNets || [])) affectedNets[n] = 1;
out.replaced = [];
out.replaceErrors = [];
out.replaceMissed = [];
let libUuid = null;
try { libUuid = await eda.lib_LibrariesList.getSystemLibraryUuid(); }
catch (e) { out.libErr = errStr(e); }

// 读已有元件：designator -> primitiveId + 原坐标。位号在生成时已固定（G23），可直接对。
const oldComp = {};
try {
  const elsRaw = peelVal(await eda.sch_Document.getElementsInRegion(Object.assign({}, base, {
    region: { minX: 10, minY: 10, maxX: PW - 10, maxY: PH - 10 },
  })));
  const els = Array.isArray(elsRaw) ? elsRaw : ((elsRaw && (elsRaw.elements || elsRaw.items)) || []);
  for (const e of els) {
    if (!/Component/i.test(String(e.type || e.kind || ''))) continue;
    const id = e.primitiveId || e.id;
    if (!id) continue;
    try {
      const det = peelVal(await eda.sch_SourcePrimitiveComponent.get(
        Object.assign({}, base, { primitiveId: id })));
      const dg = (det && det.designator) || e.designator || null;
      if (!dg) continue;
      oldComp[dg] = { id: id,
        x: (det && det.x !== undefined) ? det.x : e.x,
        y: (det && det.y !== undefined) ? det.y : e.y };
    } catch (e2) { out.replaceErrors.push('读元件 ' + (e.designator || id) + ' 失败：' + errStr(e2)); }
  }
} catch (e) { out.replaceErrors.push('读元件列表失败：' + errStr(e)); }

// 器件定位的精简版：编号 > 料号 > 值+封装。增量只动一两个件，不必复制主模板全套模糊兜底。
const findDev = async (d) => {
  if (d.lcsc) {
    try {
      const rr = peelVal(await eda.lib_Device.getByLcscIds([d.lcsc], libUuid, true));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      if (a.length) return a[0];
    } catch (e) {}
  }
  if (d.pin) {
    try {
      const rr = peelVal(await eda.lib_Device.search(d.pin, libUuid, undefined, undefined, 10, 1));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      const hit = a.find((x) => String(x.name || '').toUpperCase() === String(d.pin).toUpperCase());
      if (hit) return hit;
    } catch (e) {}
  }
  if (d.value) {
    try {
      const rr = peelVal(await eda.lib_Device.search(String(d.value), libUuid, undefined, undefined, 30, 1));
      const a = Array.isArray(rr) ? rr : ((rr && (rr.list || rr.devices)) || []);
      const norm = (s) => String(s || '').toUpperCase().replace(/\s/g, '');
      const hit = a.find((x) => norm((x.otherProperty || {})['Value']) === norm(d.value));
      if (hit) return hit;
    } catch (e) {}
  }
  return null;
};

// 先删旧件（含被移除的位号），再在原坐标放回新件——布局保持不变。
for (const ref of changedRefs.concat(removedRefs)) {
  const c = oldComp[ref];
  if (!c) { out.replaceMissed.push(ref); continue; }
  try {
    await eda.sch_PrimitiveComponent.delete([c.id]);
    out.replaced.push({ ref: ref, action: 'deleted' });
  } catch (e) { out.replaceErrors.push('删除 ' + ref + ' 失败：' + errStr(e)); }
}
const newByRef = {};
for (const d of (CFG.devices || [])) newByRef[d.ref] = d;
for (const ref of changedRefs) {
  const d = newByRef[ref], c = oldComp[ref];
  if (!d || !c) continue;
  const dev = await findDev(d);
  if (!dev) { out.replaceErrors.push('库里找不到新器件：' + ref + '/' + (d.value || d.lcsc)); continue; }
  try {
    const r = await eda.sch_SourcePrimitiveComponent.add(Object.assign({}, base, {
      libraryUuid: dev.libraryUuid || libUuid, name: dev.name,
      x: c.x, y: c.y, designator: ref,
    }));
    const v = (r && r.value) || {};
    out.replaced.push({ ref: ref, action: 'placed', ok: !!v.primitiveId,
      device: dev.name, lcsc: d.lcsc, x: c.x, y: c.y });
  } catch (e) { out.replaceErrors.push('放置 ' + ref + ' 失败：' + errStr(e)); }
}
if (out.replaced.length) out.steps.push('replaceComponents');
await kitRefreshGlobal();
