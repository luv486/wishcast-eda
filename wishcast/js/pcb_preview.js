// 板图预览脚本：在已经跑完 PCB 阶段的同一无界面会话里，把真实 PCB 画布抓成 PNG。
//
// 为什么放这里（而不是 Python 侧事后拼一张）：
//   - 真实 2D 画布渲染带覆铜、走线、丝印、焊盘，是"用户看到的那块板"；
//     mock 的 board_preview.svg 只是示意图，不能冒充真板。
//   - 无界面会话里 `getCurrentRenderedAreaImage(tabId)` 可用（2027-01-02 真机探针实测，
//     217 KB PNG，约 15 s）；先 `zoomToAllPrimitives(tabId)` 把全板适配进视口，
//     否则抓到的只是放大后的局部。
//   - 光追 3D（pcb_RayTracerEngine.init/exportImage）文档标明 headless 不可用，实测
//     init 后 180 s 超时，不在这儿用。
//
// 图像以 base64 回传 Python 侧落盘（工程已打开后 sys_FileSystem 对外部目录写入受限）。
// 本步骤是加分项：任何异常只写 error，不影响已有交付结论。
const out = {};
const sleep = (ms) => new Promise(r => setTimeout(r, ms));
const val = (r) => (r && typeof r === 'object' && 'value' in r && 'ok' in r) ? r.value : r;
const PROJ = %PROJECT%;
try {
  let opened = false;
  for (let i = 0; i < 8 && !opened; i++) {
    try { await eda.dmt_Project.openProject(PROJ); } catch (e) { out.openErr = String((e && e.message) || e); }
    try { if (await eda.dmt_Project.waitForReady()) opened = true; } catch (e) {}
    if (!opened) await sleep(800);
  }
  out.opened = opened;
  const boards = val(await eda.dmt_Board.getAllBoardsInfo()) || [];
  const b = boards.find(x => x.pcb && x.pcb.uuid);
  if (!b) { out.error = '工程里找不到 PCB 文档'; return out; }
  let tabId = null;
  try { tabId = await eda.dmt_EditorControl.openDocument(b.pcb.uuid); } catch (e) { out.tabErr = String((e && e.message) || e); }
  out.tabId = tabId;
  await sleep(2500);
  try { out.bounds = await eda.dmt_EditorControl.zoomToAllPrimitives(tabId); } catch (e) { out.zoomErr = String((e && e.message) || e); }
  await sleep(1600);
  let blob = null;
  try { blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(tabId); } catch (e) { out.imgErr = String((e && e.message) || e); }
  if (!blob) {
    try { blob = await eda.dmt_EditorControl.getCurrentRenderedAreaImage(); } catch (e) { out.imgErr2 = String((e && e.message) || e); }
  }
  if (!blob) { out.error = out.imgErr || out.imgErr2 || '画布没有返回图像'; return out; }
  out.size = blob.size;
  out.type = blob.type;
  const buf = new Uint8Array(await blob.arrayBuffer());
  let bin = '';
  const chunk = 0x8000;
  for (let i = 0; i < buf.length; i += chunk) {
    bin += String.fromCharCode.apply(null, buf.subarray(i, i + chunk));
  }
  out.b64 = btoa(bin);
} catch (e) {
  out.error = String((e && e.message) || e);
}
return out;
