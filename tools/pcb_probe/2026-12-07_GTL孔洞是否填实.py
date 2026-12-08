"""检查 GTL 里 keyhole 的孔洞到底有没有被扣掉。

背景：新加的面积判据报"Gerber 铜面积 = 设计值的 3.9～6.6 倍"。
两种可能：(a) 真的被填实了；(b) 我的面积算法把孔算成了正面积。
这个探针把 region 的点序列摊开看：keyhole 的特征是"外圈 -> 孔起点 -> 反向绕孔
-> 回孔起点 -> 回到外圈点"，因此点列里必有重复点，且子路径方向相反。

判据：实心 region 的 shoelace 面积 ≈ bbox 面积的 0.7～1.0；
      带孔 region 会明显小于 bbox 面积。
"""
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from image2pcb.verify import _Layer  # noqa: E402


def shoelace(pts) -> float:
    a = 0.0
    n = len(pts)
    for i in range(n):
        x1, y1 = pts[i]
        x2, y2 = pts[(i + 1) % n]
        a += x1 * y2 - x2 * y1
    return a / 2.0


def main(zip_path: str) -> int:
    zf = zipfile.ZipFile(zip_path)
    names = [n for n in zf.namelist() if n.lower().endswith(".gtl")]
    if not names:
        print("没找到 GTL，包内文件：", zf.namelist())
        return 1
    lay = _Layer(zf.read(names[0]).decode("utf-8", "replace"))
    print(f"{names[0]}：regions={len(lay.regions)} strokes={len(lay.strokes)}")
    print(f"总面积(代数和)={lay.area():.2f}mm²")
    for i, ring in enumerate(lay.regions):
        xs = [p[0] for p in ring]
        ys = [p[1] for p in ring]
        bw, bh = max(xs) - min(xs), max(ys) - min(ys)
        box = bw * bh
        a = shoelace(ring)
        dup = len(ring) - len(set(ring))
        print(f"  #{i}: pts={len(ring)} dup={dup} bbox={bw:.2f}x{bh:.2f}"
              f" box_area={box:.1f} shoelace={a:.1f} fill={abs(a) / box * 100 if box else 0:.0f}%")
        if len(ring) < 40:
            print("      前 12 点：", [tuple(round(c, 2) for c in p) for p in ring[:12]])
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "gerber.zip"))
