"""暴雨积水核查的核心纯算法模块（不依赖 Flask）。

业务规则
========
1. 两期影像（灾前 pre / 灾后 post），每期最多 40 条判读记录。
2. 每条记录包含：片号、优先级（整数，越大优先级越高）、矩形整数米坐标、
   判读结果（干地 / 积水）。
3. 对核查范围内任意一处，逐期取「覆盖该处的最高优先级」记录：
   - 最高优先级中同时出现干地和积水 -> 冲突
   - 没有任何记录覆盖             -> 缺判
   - 否则取该最高优先级的判读结果。
4. 按两期状态的 4x4 组合统计精确面积，每一处只计一次。
5. 支持临时排除某一期的若干影像（片号），按剩余证据重新计算。

实现方法
========
对核查矩形与所有相关矩形的边做坐标压缩，形成初等网格：每个网格单元内部
任一时期的状态恒定。网格数量只与矩形边数（即记录条数）有关，与坐标的绝对
跨度无关，从而满足「记录数相同时扩大坐标跨度保持同等规模计算」。
同行相邻且状态与命中片号完全相同的单元合并为一个区块，用于面积下钻明细。
"""

from __future__ import annotations

import base64
import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass
from typing import Dict, Iterator, List, Optional, Sequence, Tuple

# ---- 状态常量 -----------------------------------------------------------
WATER = 1      # 积水
DRY = 2        # 干地
CONFLICT = 3   # 冲突
MISSING = 4    # 缺判

STATE_LABELS: Dict[int, str] = {
    WATER: "积水",
    DRY: "干地",
    CONFLICT: "冲突",
    MISSING: "缺判",
}
STATE_ORDER: Tuple[int, int, int, int] = (WATER, DRY, CONFLICT, MISSING)

PERIODS: Tuple[str, str] = ("pre", "post")
PERIOD_LABELS: Dict[str, str] = {"pre": "灾前", "post": "灾后"}

MAX_RECORDS_PER_PERIOD = 40


class CSVParseError(ValueError):
    """CSV 解析失败时抛出，消息可直接展示给用户。"""


@dataclass(frozen=True)
class Record:
    frame: str
    priority: int
    xmin: int
    ymin: int
    xmax: int
    ymax: int
    result: int  # WATER / DRY

    def to_dict(self) -> dict:
        return {
            "frame": self.frame,
            "priority": self.priority,
            "xmin": self.xmin,
            "ymin": self.ymin,
            "xmax": self.xmax,
            "ymax": self.ymax,
            "result": self.result,
            "result_label": STATE_LABELS[self.result],
        }


# ---- CSV 解析 -----------------------------------------------------------
_HEADER_ALIASES = {
    "frame": {"片号", "影像", "影像片号", "帧号", "frame", "frame_id", "id", "image"},
    "priority": {"优先级", "优先级别", "priority", "pri", "level", "rank"},
    "xmin": {"xmin", "x_min", "minx", "west", "左", "x0"},
    "ymin": {"ymin", "y_min", "miny", "south", "下", "y0"},
    "xmax": {"xmax", "x_max", "maxx", "east", "右", "x1"},
    "ymax": {"ymax", "y_max", "maxy", "north", "上", "y1"},
    "result": {"判读结果", "判读", "结果", "result", "interpretation", "label", "class"},
}
_REQUIRED_FIELDS = ("frame", "priority", "xmin", "ymin", "xmax", "ymax", "result")

_RESULT_WATER = {"积水", "水", "有水", "水淹", "water", "flood", "flooded", "w"}
_RESULT_DRY = {"干地", "干", "无水", "dry", "d"}

_INT_RE = re.compile(r"^[+-]?\d+$")


def decode_csv_bytes(raw: bytes) -> str:
    """按 UTF-8（含 BOM）优先、GBK 兜底解码上传字节。"""
    for encoding in ("utf-8-sig", "gbk"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    raise CSVParseError("文件编码无法识别，请使用 UTF-8 或 GBK 编码的 CSV")


def _parse_int(value: str, field: str, row_no: int) -> int:
    value = value.strip()
    if not _INT_RE.match(value):
        raise CSVParseError(f"第 {row_no} 行字段「{field}」不是整数米坐标/整数优先级：{value!r}")
    return int(value)


def _normalize_header(name: str) -> str:
    return name.strip().lstrip("\ufeff").lower()


def parse_csv(text: str) -> List[Record]:
    """解析一期判读 CSV，返回 Record 列表；失败抛 CSVParseError。

    表头支持中英文别名，判读结果支持 积水/干地（及 water/dry 等）。
    """
    reader = csv.reader(io.StringIO(text))
    rows = [row for row in reader]
    if not rows or all(not any(cell.strip() for cell in row) for row in rows):
        raise CSVParseError("CSV 内容为空")

    header = [_normalize_header(cell) for cell in rows[0]]
    col_index: Dict[str, int] = {}
    for idx, name in enumerate(header):
        for field, aliases in _HEADER_ALIASES.items():
            if name in aliases and field not in col_index:
                col_index[field] = idx
    missing = [f for f in _REQUIRED_FIELDS if f not in col_index]
    if missing:
        raise CSVParseError(
            "表头缺少必需列：" + "、".join(missing)
            + "。需要列：片号、优先级、xmin、ymin、xmax、ymax、判读结果"
        )

    records: List[Record] = []
    for offset, row in enumerate(rows[1:], start=2):
        if not any(cell.strip() for cell in row):
            continue  # 跳过整行空白
        if len(records) >= MAX_RECORDS_PER_PERIOD:
            raise CSVParseError(f"每期最多 {MAX_RECORDS_PER_PERIOD} 条判读记录")
        try:
            frame = row[col_index["frame"]].strip()
        except IndexError:
            frame = ""
        if not frame:
            raise CSVParseError(f"第 {offset} 行片号为空")
        priority = _parse_int(row[col_index["priority"]], "优先级", offset)
        xmin = _parse_int(row[col_index["xmin"]], "xmin", offset)
        ymin = _parse_int(row[col_index["ymin"]], "ymin", offset)
        xmax = _parse_int(row[col_index["xmax"]], "xmax", offset)
        ymax = _parse_int(row[col_index["ymax"]], "ymax", offset)
        if xmin >= xmax or ymin >= ymax:
            raise CSVParseError(
                f"第 {offset} 行矩形坐标无效：要求 xmin<xmax 且 ymin<ymax，"
                f"得到 ({xmin},{ymin})-({xmax},{ymax})"
            )
        result_text = row[col_index["result"]].strip().lower()
        if result_text in _RESULT_WATER:
            result = WATER
        elif result_text in _RESULT_DRY:
            result = DRY
        else:
            raise CSVParseError(
                f"第 {offset} 行判读结果无法识别：{result_text!r}，仅支持 干地 / 积水"
            )
        records.append(
            Record(
                frame=frame,
                priority=priority,
                xmin=xmin,
                ymin=ymin,
                xmax=xmax,
                ymax=ymax,
                result=result,
            )
        )

    if len(records) > MAX_RECORDS_PER_PERIOD:
        raise CSVParseError(f"每期最多 {MAX_RECORDS_PER_PERIOD} 条判读记录")
    return records


# ---- 平面剖分与面积计算 -------------------------------------------------
@dataclass(frozen=True)
class _Clipped:
    frame: str
    priority: int
    result: int
    xmin: int
    ymin: int
    xmax: int
    ymax: int


def _clip(rec: Record, bbox: Tuple[int, int, int, int]) -> Optional[_Clipped]:
    bx0, by0, bx1, by1 = bbox
    x0 = max(rec.xmin, bx0)
    y0 = max(rec.ymin, by0)
    x1 = min(rec.xmax, bx1)
    y1 = min(rec.ymax, by1)
    if x0 < x1 and y0 < y1:
        return _Clipped(rec.frame, rec.priority, rec.result, x0, y0, x1, y1)
    return None


def _period_cell_state(
    clipped: Sequence[_Clipped],
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> Tuple[int, Tuple[str, ...]]:
    """返回某网格单元在一期内的状态与最高优先级全部片号。"""
    best_priority: Optional[int] = None
    best_frames: List[str] = []
    best_results = set()
    for c in clipped:
        # 网格边与矩形边对齐：覆盖整个单元或完全不覆盖
        if c.xmin <= x0 and c.ymin <= y0 and c.xmax >= x1 and c.ymax >= y1:
            if best_priority is None or c.priority > best_priority:
                best_priority = c.priority
                best_frames = [c.frame]
                best_results = {c.result}
            elif c.priority == best_priority:
                if c.frame not in best_frames:
                    best_frames.append(c.frame)
                best_results.add(c.result)
    if best_priority is None:
        return MISSING, ()
    if len(best_results) > 1:
        return CONFLICT, tuple(best_frames)
    (only,) = best_results
    return only, tuple(best_frames)


def _row_runs(states, xs):
    """把一行单元按键（两期状态 + 两期命中片号）合并为连续区块。

    只遍历一次、边生成边交出 ``(key, x_start, width)``，不保留整行区块列表，
    因此调用方的额外内存为 O(nx) 而非 O(nx*ny)。
    """
    if not states:
        return
    run_i = 0
    run_key = states[0]
    for i in range(1, len(states) + 1):
        cur_key = states[i] if i < len(states) else None
        if cur_key != run_key:
            yield run_key, xs[run_i], xs[i] - xs[run_i]
            run_i = i
            run_key = cur_key


def _prepare_grid(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> dict:
    """排除影像、裁剪到核查范围并收集剖分边。

    返回 ``{"bbox": ..., "xs": ..., "ys": ..., "clipped": {...},
    "period_meta": {...}}``。网格规模只取决于记录条数，与坐标跨度无关。
    """
    bx0, by0, bx1, by1 = bbox
    exclusions = exclusions or {}
    xs_set = {bx0, bx1}
    ys_set = {by0, by1}
    clipped_by_period: Dict[str, List[_Clipped]] = {}
    period_meta: Dict[str, dict] = {}

    for period in PERIODS:
        excluded = set(exclusions.get(period, ()))
        clipped: List[_Clipped] = []
        all_frames: List[str] = []
        used_frames: List[str] = []
        for rec in records_by_period.get(period, ()):
            if rec.frame not in all_frames:
                all_frames.append(rec.frame)
            if rec.frame in excluded:
                continue
            c = _clip(rec, bbox)
            if c is None:
                continue
            clipped.append(c)
            xs_set.add(c.xmin)
            xs_set.add(c.xmax)
            ys_set.add(c.ymin)
            ys_set.add(c.ymax)
            if rec.frame not in used_frames:
                used_frames.append(rec.frame)
        clipped_by_period[period] = clipped
        period_meta[period] = {
            "record_count": len(records_by_period.get(period, ())),
            "frames": all_frames,
            "used_frames": used_frames,
            "excluded_frames": [f for f in all_frames if f in excluded],
        }

    return {
        "bbox": (bx0, by0, bx1, by1),
        "xs": sorted(xs_set),
        "ys": sorted(ys_set),
        "clipped": clipped_by_period,
        "period_meta": period_meta,
    }


def _cell_key(
    pre_clipped: Sequence[_Clipped],
    post_clipped: Sequence[_Clipped],
    x0: int,
    y0: int,
    x1: int,
    y1: int,
) -> Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]:
    pre_state, pre_frames = _period_cell_state(pre_clipped, x0, y0, x1, y1)
    post_state, post_frames = _period_cell_state(post_clipped, x0, y0, x1, y1)
    return pre_state, post_state, pre_frames, post_frames


def _cell_matches(
    key: Tuple[int, int, Tuple[str, ...], Tuple[str, ...]],
    pre_state: int,
    post_state: int,
) -> bool:
    return key[0] == pre_state and key[1] == post_state


def compute(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> dict:
    """按业务规则计算核查结果。

    :param records_by_period: {"pre": [Record...], "post": [Record...]}
    :param bbox: (xmin, ymin, xmax, ymax)，整数米
    :param exclusions: 每期临时排除的片号列表
    :return: 可直接 JSON 序列化的结果字典（矩阵面积 + 区块数，**不含**明细）

    明细由 :func:`iter_blocks` 按游标分批生成，避免把 nx*ny 网格和全量区块
    常驻内存。
    """
    grid = _prepare_grid(records_by_period, bbox, exclusions)
    bx0, by0, bx1, by1 = grid["bbox"]
    xs, ys = grid["xs"], grid["ys"]
    nx = len(xs) - 1
    ny = len(ys) - 1
    pre_clipped = grid["clipped"]["pre"]
    post_clipped = grid["clipped"]["post"]
    # 汇总只需当前行：状态与片号元组逐单元共享，内存随边数线性增长（nx），
    # 不随 nx*ny 增长；也不构造全量区块列表。
    row_cells = {
        pre: {post: {"area": 0, "block_count": 0} for post in STATE_ORDER}
        for pre in STATE_ORDER
    }
    block_count = 0

    # 逐行流式判定两期状态，并把同行相邻、键相同（两期状态 + 两期命中片号
    # 集合）的单元合并成一个区块。面积/区块数在本次遍历中直接累计。
    for j in range(ny):
        y0, y1 = ys[j], ys[j + 1]
        row_height = y1 - y0
        cur_states: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = []
        for i in range(nx):
            x0, x1 = xs[i], xs[i + 1]
            cur_states.append(_cell_key(pre_clipped, post_clipped, x0, y0, x1, y1))

        for key, x_start, width in _row_runs(cur_states, xs):
            pre_s, post_s, _pre_frames, _post_frames = key
            cell = row_cells[pre_s][post_s]
            cell["area"] += width * row_height
            cell["block_count"] += 1
            block_count += 1
        # 每行处理完毕后即可丢弃，峰值内存 O(nx)，与 ny 无关。
        del cur_states

    table = {
        pre: {
            post: dict(row_cells[pre][post])
            for post in STATE_ORDER
        }
        for pre in STATE_ORDER
    }

    bbox_area = (bx1 - bx0) * (by1 - by0)
    summed = sum(table[p][q]["area"] for p in STATE_ORDER for q in STATE_ORDER)
    assert summed == bbox_area, f"面积对账失败：{summed} != {bbox_area}"

    matrix = []
    for pre in STATE_ORDER:
        row_out = []
        for post in STATE_ORDER:
            cell = table[pre][post]
            row_out.append(
                {
                    "pre_state": pre,
                    "post_state": post,
                    "pre_label": STATE_LABELS[pre],
                    "post_label": STATE_LABELS[post],
                    "area": cell["area"],
                    "block_count": cell["block_count"],
                    "is_new_water": post == WATER and pre != WATER,
                }
            )
        matrix.append(row_out)

    return {
        "bbox": {"xmin": bx0, "ymin": by0, "xmax": bx1, "ymax": by1, "area": bbox_area},
        "state_labels": {str(k): v for k, v in STATE_LABELS.items()},
        "state_order": list(STATE_ORDER),
        "matrix": matrix,
        "totals": {
            "bbox_area": bbox_area,
            "grid_cells": nx * ny,
            "block_count": block_count,
            "x_edges": len(xs),
            "y_edges": len(ys),
        },
        "periods": grid["period_meta"],
    }


def _block_from_run(key, x0, x1, y0, y1) -> dict:
    pre_s, post_s, pre_frames, post_frames = key
    return {
        "xmin": x0,
        "ymin": y0,
        "xmax": x1,
        "ymax": y1,
        "area": (x1 - x0) * (y1 - y0),
        "pre_state": pre_s,
        "post_state": post_s,
        "pre_frames": list(pre_frames),
        "post_frames": list(post_frames),
    }


def iter_blocks(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
    pre_state: Optional[int] = None,
    post_state: Optional[int] = None,
    cursor: Optional[Tuple[int, int]] = None,
) -> Iterator[dict]:
    """按「行优先、行内自左向右」的固定顺序逐块产出某组合格的区块明细。

    :param pre_state/post_state: 只产出该 4x4 组合的区块；None 表示不过滤。
    :param cursor: ``(y, x)`` 坐标，从该位置起继续（含该位置）；None 表示从头。
    :yield: 可直接 JSON 序列化的区块字典

    生成器逐行推进，任一时刻只保留当前行 O(nx) 的单元状态，额外内存不随
    ``nx*ny`` 增长；调用方可按批取用，无需一次物化全部区块。区块划分与顺序
    沿用既有规则（同行相邻同键合并、行优先），因此游标只需「行起点 y +
    行内左边界 x」即可精确续查。
    """
    grid = _prepare_grid(records_by_period, bbox, exclusions)
    xs, ys = grid["xs"], grid["ys"]
    nx = len(xs) - 1
    ny = len(ys) - 1
    pre_clipped = grid["clipped"]["pre"]
    post_clipped = grid["clipped"]["post"]

    cur_y = cursor[0] if cursor else None
    cur_x = cursor[1] if cursor else None
    for j in range(ny):
        y0, y1 = ys[j], ys[j + 1]
        if cur_y is not None and y0 < cur_y:
            continue  # 游标之前的行整行跳过，不构建单元状态
        row_from = cur_x if (cur_y is not None and y0 == cur_y) else None
        row_states: List[Tuple[int, int, Tuple[str, ...], Tuple[str, ...]]] = [
            _cell_key(pre_clipped, post_clipped, xs[i], y0, xs[i + 1], y1)
            for i in range(nx)
        ]
        for key, x_start, width in _row_runs(row_states, xs):
            if row_from is not None and x_start < row_from:
                continue
            if pre_state is None or _cell_matches(key, pre_state, post_state):
                yield _block_from_run(key, x_start, x_start + width, y0, y1)
        # 本行处理完毕即可释放，峰值内存 O(nx)。
        del row_states


MAX_DETAIL_PAGE = 100


def page_blocks(
    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
    pre_state: int = WATER,
    post_state: int = WATER,
    cursor: Optional[Tuple[int, int]] = None,
    limit: int = MAX_DETAIL_PAGE,
) -> dict:
    """分批取某组合格的区块明细，最多 ``MAX_DETAIL_PAGE``（100）条一批。

    :param cursor: 上一批返回的 ``next_cursor``（``[行起点 y, 行内左边界 x]``）；
        None 表示第一批从头开始。下一批从上次停下的区块之后接着查。
    :return: ``{"blocks": [...], "returned": int,
        "next_cursor": [y, x]|None, "has_more": bool}``

    额外内存 O(nx + limit)，不物化全量区块，也不随 nx*ny 增长。
    """
    limit = max(1, min(int(limit), MAX_DETAIL_PAGE))
    blocks: List[dict] = []
    has_more = False
    for block in iter_blocks(
        records_by_period, bbox, exclusions, pre_state, post_state, cursor
    ):
        if len(blocks) >= limit:
            has_more = True
            break
        blocks.append(block)
    last = blocks[-1] if blocks else None
    next_cursor = [last["ymin"], last["xmax"]] if (has_more and last) else None
    return {
        "blocks": blocks,
        "returned": len(blocks),
        "next_cursor": next_cursor,
        "has_more": has_more,
    }


def result_fingerprint(    records_by_period: Dict[str, Sequence[Record]],
    bbox: Tuple[int, int, int, int],
    exclusions: Optional[Dict[str, Sequence[str]]] = None,
) -> str:
    """计算结果指纹：范围 + 两期生效 CSV 记录 + 排除项任一变化都会改变。

    只做哈希，不保留额外副本；同一状态稳定可复现。
    """
    exclusions = exclusions or {}
    payload = {
        "bbox": list(bbox),
        "periods": {
            period: [
                [r.frame, r.priority, r.xmin, r.ymin, r.xmax, r.ymax, r.result]
                for r in records_by_period.get(period, ())
            ]
            for period in PERIODS
        },
        "exclusions": {
            period: list(exclusions.get(period, ())) for period in PERIODS
        },
    }
    raw = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return base64.urlsafe_b64encode(hashlib.sha256(raw.encode("utf-8")).digest())[:22].decode("ascii")


def encode_cursor(j: int, k: int, x: Optional[int]) -> str:
    raw = json.dumps({"j": j, "k": k, "x": x}, separators=(",", ":")).encode("ascii")
    return base64.urlsafe_b64encode(raw).decode("ascii")


def decode_cursor(token: Optional[str]) -> Optional[Tuple[int, int, Optional[int]]]:
    if not token:
        return None
    try:
        obj = json.loads(base64.urlsafe_b64decode(token.encode("ascii")).decode("ascii"))
        return int(obj["j"]), int(obj["k"]), (None if obj.get("x") is None else int(obj["x"]))
    except Exception as exc:  # noqa: BLE001 - 非法游标一律视为从头
        raise ValueError(f"无效的明细游标：{token!r}") from exc


def sample_csv(period: str) -> str:
    if period == "pre":
        rows = [
            ["片号", "优先级", "xmin", "ymin", "xmax", "ymax", "判读结果"],
            ["PRE-A01", "5", "0", "0", "60", "60", "干地"],
            ["PRE-A02", "5", "60", "0", "100", "60", "干地"],
            ["PRE-B01", "3", "20", "20", "80", "80", "干地"],
        ]
    else:
        rows = [
            ["片号", "优先级", "xmin", "ymin", "xmax", "ymax", "判读结果"],
            ["POST-A01", "5", "0", "0", "60", "60", "干地"],
            ["POST-A02", "5", "60", "0", "100", "60", "积水"],
            ["POST-B01", "3", "20", "20", "80", "80", "积水"],
        ]
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerows(rows)
    return buf.getvalue()
