"""异形板框自检算法的离线探针：用参数化图形验判据，不跑整条链路。

为什么单独做：细颈/凹角的判据很容易写反（社区记录了两次失败尝试），
在合成图形上先确认"该报的报、不该报的不报"，再接入主流程。
"""
import math
import sys

sys.path.insert(0, "D:/ai_work/projects/jlc-eda-agent")
sys.path.insert(0, "D:/ai_work/py_site-packages")

from image2pcb.outline_check import (check_outline, min_neck_width_mm,
                                     find_self_intersection, concave_stats)


def rect(w, h):
    return [(0, 0), (w, 0), (w, h), (0, h)]


def dumbbell(bar=5.0, size=20.0):
    """两块方形，中间一根 bar 宽的桥——经典细颈。

    必须真的是两块由桥相连：腐蚀到 bar/2 时板体裂成两块，判据才该报。
    第一版把桥画成从方块边上伸出去的一根横条，那是"细长凸起"——腐蚀掉它主体
    仍连通，判据（社区的判据同样）本来就不报这类。形状画错会让判据背锅。
    """
    s = size
    gap = 14.0
    x2 = s + gap
    mid = s / 2
    return [(0, 0), (s, 0), (s, mid - bar / 2), (x2, mid - bar / 2),
            (x2, 0), (x2 + s, 0), (x2 + s, s), (x2, s),
            (x2, mid + bar / 2), (s, mid + bar / 2), (s, s), (0, s)]


def star(points=5, r_out=30.0, r_in=12.0):
    out = []
    for i in range(points * 2):
        r = r_out if i % 2 == 0 else r_in
        a = math.pi / 2 + i * math.pi / points
        out.append((r * math.cos(a), r * math.sin(a)))
    return out


def u_shape(slot=1.0, depth=20.0, width=40.0):
    """一条 slot 宽、depth 深的窄凹槽，刀进不去。"""
    return [(0, 0), (width, 0), (width, 60), (width / 2 + slot / 2, 60),
            (width / 2 + slot / 2, 60 - depth), (width / 2 - slot / 2, 60 - depth),
            (width / 2 - slot / 2, 60), (0, 60)]


def bowtie():
    return [(0, 0), (20, 20), (20, 0), (0, 20)]


cases = [
    ("矩形 50x50", rect(50, 50), {"neck_min": 40, "tight": 0}),
    ("哑铃 桥宽5", dumbbell(5, 20), {"neck_max": 8, "neck_min": 3.5, "tight": 0}),
    ("五角星", star(), {"neck_min": 10, "tight": 0}),
    ("细条 50x0.3", rect(50, 0.3), {"neck_max": 0.6}),
    ("窄凹槽 1mm", u_shape(1.0), {"tight": 1}),   # 一个槽只有一条槽底边
    ("宽凹槽 12mm", u_shape(12.0), {"tight": 0}),
]

print(f"{'图形':<16}{'点':>4}{'宽x高':>14}{'最窄':>8}{'凹口':>6}  判定")
print("-" * 78)
fail = 0
for name, ring, exp in cases:
    rep = check_outline(ring)
    neck = rep.min_neck_mm
    print(f"{name:<16}{rep.vertex_count:>4}"
          f"{rep.width_mm:>7.1f}x{rep.height_mm:<6.1f}"
          f"{(neck if neck is not None else -1):>8.2f}{rep.tight_concaves:>6}"
          f"  {'OK' if rep.ok else 'ERR'}"
          f"{'' if not rep.warnings else ' | ' + rep.warnings[0].code}")
    if "neck_min" in exp and (neck is None or neck < exp["neck_min"]):
        print(f"    !! 期望最窄 >= {exp['neck_min']}，实测 {neck}")
        fail += 1
    if "neck_max" in exp and (neck is None or neck > exp["neck_max"]):
        print(f"    !! 期望最窄 <= {exp['neck_max']}，实测 {neck}")
        fail += 1
    if "tight" in exp and rep.tight_concaves != exp["tight"]:
        print(f"    !! 期望凹口 {exp['tight']} 处，实测 {rep.tight_concaves}")
        fail += 1

print("\n自交检测：")
for name, ring in [("领结(自交)", bowtie()), ("矩形(正常)", rect(50, 50)),
                   ("哑铃(正常)", dumbbell(5, 20))]:
    bad = find_self_intersection(ring)
    print(f"  {name:<12}{'检出 ' + str(bad) if bad else '未检出'}")

print(f"\n{'全部通过' if fail == 0 else str(fail) + ' 项不符'}")
