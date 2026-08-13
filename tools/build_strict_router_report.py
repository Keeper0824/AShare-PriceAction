from __future__ import annotations

import csv
import json
import struct
import zlib
from datetime import date
from pathlib import Path
from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_ALIGN_VERTICAL, WD_CELL_VERTICAL_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor


ROOT = Path(__file__).resolve().parents[1]
SOURCE = (
    ROOT
    / "reports/experiments/hierarchical_single_strategy_router_2018_2026/strict_single_audit"
    / "six_strategy_box_integration/depressed_range_cash_gate"
)
OUT = ROOT / "reports/交付"
DOCX = OUT / "严格单策略切换_弱势门现金_平台接入与回测报告.docx"
CHART = OUT / "严格单策略切换_净值与年度收益.png"

NAVY = "17324D"
BLUE = "286A8E"
TEAL = "0F8B8D"
PALE = "EAF2F6"
PALE_TEAL = "E7F5F3"
GOLD = "D89B2B"
RED = "B64949"
GRAY = "5F6B76"
LIGHT = "F5F7F9"
WHITE = "FFFFFF"


def set_cell_shading(cell, color: str) -> None:
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), color)


def set_cell_margins(cell, top=90, start=110, bottom=90, end=110) -> None:
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for margin, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = tc_mar.find(qn(f"w:{margin}"))
        if node is None:
            node = OxmlElement(f"w:{margin}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def set_repeat_table_header(row) -> None:
    tr_pr = row._tr.get_or_add_trPr()
    tbl_header = OxmlElement("w:tblHeader")
    tbl_header.set(qn("w:val"), "true")
    tr_pr.append(tbl_header)


def set_table_fixed(table, widths_cm: list[float]) -> None:
    table.autofit = False
    tbl_pr = table._tbl.tblPr
    layout = tbl_pr.find(qn("w:tblLayout"))
    if layout is None:
        layout = OxmlElement("w:tblLayout")
        tbl_pr.append(layout)
    layout.set(qn("w:type"), "fixed")
    for row in table.rows:
        for index, cell in enumerate(row.cells):
            cell.width = Cm(widths_cm[index])
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margins(cell)


def remove_table_borders(table) -> None:
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        tag = borders.find(qn(f"w:{edge}"))
        if tag is None:
            tag = OxmlElement(f"w:{edge}")
            borders.append(tag)
        tag.set(qn("w:val"), "nil")


def set_run_font(run, name="Microsoft YaHei", size=10.5, color=None, bold=None) -> None:
    run.font.name = name
    run._element.rPr.rFonts.set(qn("w:eastAsia"), name)
    run.font.size = Pt(size)
    if color:
        run.font.color.rgb = RGBColor.from_string(color)
    if bold is not None:
        run.bold = bold


def add_page_number(paragraph) -> None:
    paragraph.alignment = WD_ALIGN_PARAGRAPH.RIGHT
    run = paragraph.add_run("第 ")
    set_run_font(run, size=8.5, color=GRAY)
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = "PAGE"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    run._r.append(begin)
    run._r.append(instr)
    run._r.append(end)
    tail = paragraph.add_run(" 页")
    set_run_font(tail, size=8.5, color=GRAY)


def style_document(doc: Document) -> None:
    section = doc.sections[0]
    section.top_margin = Cm(1.6)
    section.bottom_margin = Cm(1.5)
    section.left_margin = Cm(1.8)
    section.right_margin = Cm(1.8)
    section.header_distance = Cm(0.65)
    section.footer_distance = Cm(0.65)
    normal = doc.styles["Normal"]
    normal.font.name = "Microsoft YaHei"
    normal._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
    normal.font.size = Pt(10.5)
    normal.font.color.rgb = RGBColor.from_string("243746")
    normal.paragraph_format.space_after = Pt(5)
    normal.paragraph_format.line_spacing = 1.18
    for style_name, size, color in (
        ("Title", 26, NAVY),
        ("Heading 1", 17, NAVY),
        ("Heading 2", 13, BLUE),
        ("Heading 3", 11, TEAL),
    ):
        style = doc.styles[style_name]
        style.font.name = "Microsoft YaHei"
        style._element.rPr.rFonts.set(qn("w:eastAsia"), "Microsoft YaHei")
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        style.font.bold = True
        style.paragraph_format.keep_with_next = True
        style.paragraph_format.space_before = Pt(12 if style_name != "Heading 1" else 16)
        style.paragraph_format.space_after = Pt(5)
    doc.styles["Title"].paragraph_format.space_after = Pt(10)


def add_header_footer(doc: Document) -> None:
    for section in doc.sections:
        header = section.header
        table = header.add_table(rows=1, cols=2, width=Cm(17.4))
        set_table_fixed(table, [11.7, 5.7])
        remove_table_borders(table)
        left = table.cell(0, 0).paragraphs[0]
        run = left.add_run("PA RULE ENGINE  /  STRATEGY MEMO")
        set_run_font(run, size=8.5, color=BLUE, bold=True)
        right = table.cell(0, 1).paragraphs[0]
        right.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        run = right.add_run("严格单策略切换 · 冻结版")
        set_run_font(run, size=8.5, color=GRAY)
        footer = section.footer
        paragraph = footer.paragraphs[0]
        add_page_number(paragraph)


def add_label(doc: Document, text: str, color=TEAL) -> None:
    p = doc.add_paragraph()
    p.paragraph_format.space_after = Pt(3)
    run = p.add_run(text.upper())
    set_run_font(run, size=8.5, color=color, bold=True)


def add_body(doc: Document, text: str, *, bold_prefix: str | None = None) -> None:
    p = doc.add_paragraph()
    if bold_prefix and text.startswith(bold_prefix):
        run = p.add_run(bold_prefix)
        set_run_font(run, bold=True, color=NAVY)
        run = p.add_run(text[len(bold_prefix) :])
        set_run_font(run)
    else:
        run = p.add_run(text)
        set_run_font(run)


def add_bullets(doc: Document, items: list[str]) -> None:
    for item in items:
        p = doc.add_paragraph(style="List Bullet")
        p.paragraph_format.left_indent = Cm(0.55)
        p.paragraph_format.first_line_indent = Cm(-0.25)
        p.paragraph_format.space_after = Pt(3)
        set_run_font(p.add_run(item))


def add_numbered(doc: Document, items: list[str]) -> None:
    for item in items:
        p = doc.add_paragraph(style="List Number")
        p.paragraph_format.left_indent = Cm(0.65)
        p.paragraph_format.first_line_indent = Cm(-0.3)
        p.paragraph_format.space_after = Pt(4)
        set_run_font(p.add_run(item))


def add_callout(doc: Document, title: str, body: str, *, color=PALE_TEAL, accent=TEAL) -> None:
    table = doc.add_table(rows=1, cols=2)
    set_table_fixed(table, [0.22, 17.0])
    remove_table_borders(table)
    tr_pr = table.rows[0]._tr.get_or_add_trPr()
    cant_split = OxmlElement("w:cantSplit")
    tr_pr.append(cant_split)
    set_cell_shading(table.cell(0, 0), accent)
    set_cell_shading(table.cell(0, 1), color)
    p = table.cell(0, 1).paragraphs[0]
    p.paragraph_format.space_after = Pt(2)
    run = p.add_run(title + "\n")
    set_run_font(run, size=10.5, color=NAVY, bold=True)
    run = p.add_run(body)
    set_run_font(run, size=9.7, color="334A5A")
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def add_table(doc: Document, headers: list[str], rows: list[list[str]], widths: list[float]) -> None:
    table = doc.add_table(rows=1, cols=len(headers))
    table.style = "Table Grid"
    set_table_fixed(table, widths)
    for index, header in enumerate(headers):
        cell = table.cell(0, index)
        set_cell_shading(cell, NAVY)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        set_run_font(p.add_run(header), size=9, color=WHITE, bold=True)
    set_repeat_table_header(table.rows[0])
    for row_index, values in enumerate(rows):
        cells = table.add_row().cells
        for index, value in enumerate(values):
            if row_index % 2:
                set_cell_shading(cells[index], LIGHT)
            p = cells[index].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT if index == 0 else WD_ALIGN_PARAGRAPH.CENTER
            set_run_font(p.add_run(str(value)), size=8.8)
    doc.add_paragraph().paragraph_format.space_after = Pt(0)


def load_data():
    audit = json.loads((SOURCE / "final_audit.json").read_text(encoding="utf-8"))
    yearly = audit["max20"]["yearly_metrics"]
    equity = []
    with (SOURCE / "max20_equity_curve.csv").open(encoding="utf-8-sig", newline="") as handle:
        for row in csv.DictReader(handle):
            equity.append((row["date"], float(row["equity"])))
    comparison = []
    with (SOURCE / "comparison.csv").open(encoding="utf-8-sig", newline="") as handle:
        comparison = list(csv.DictReader(handle))
    return audit, yearly, equity, comparison


def make_chart(yearly, equity) -> None:
    """Draw a dependency-free PNG; labels live in the Word caption/table."""

    width, height = 1500, 500
    pixels = bytearray([255] * width * height * 3)

    def color(hex_value: str):
        return tuple(int(hex_value[i : i + 2], 16) for i in (0, 2, 4))

    def point(x: int, y: int, rgb, radius=1):
        for yy in range(max(0, y - radius), min(height, y + radius + 1)):
            for xx in range(max(0, x - radius), min(width, x + radius + 1)):
                offset = (yy * width + xx) * 3
                pixels[offset : offset + 3] = bytes(rgb)

    def line(x0, y0, x1, y1, rgb, thickness=1):
        dx, dy = abs(x1 - x0), -abs(y1 - y0)
        sx, sy = (1 if x0 < x1 else -1), (1 if y0 < y1 else -1)
        err = dx + dy
        while True:
            point(x0, y0, rgb, thickness)
            if x0 == x1 and y0 == y1:
                break
            twice = 2 * err
            if twice >= dy:
                err += dy
                x0 += sx
            if twice <= dx:
                err += dx
                y0 += sy

    def rect(x0, y0, x1, y1, rgb):
        for y in range(max(0, y0), min(height, y1)):
            start = (y * width + max(0, x0)) * 3
            pixels[start : start + max(0, min(width, x1) - max(0, x0)) * 3] = bytes(rgb) * max(
                0, min(width, x1) - max(0, x0)
            )

    grid, navy, teal, red, pale = map(color, ("DCE4E9", "286A8E", "0F8B8D", "B64949", "EAF2F6"))
    left = (70, 40, 960, 445)
    right = (1030, 40, 1440, 445)
    for x0, y0, x1, y1 in (left, right):
        rect(x0, y0, x1, y1, pale)
        for step in range(5):
            y = y0 + int((y1 - y0) * step / 4)
            line(x0, y, x1, y, grid)

    values = [item[1] / 200_000 for item in equity]
    low, high = min(values), max(values)
    prior = None
    for index, value in enumerate(values):
        x = left[0] + int((left[2] - left[0] - 1) * index / max(1, len(values) - 1))
        y = left[3] - int((left[3] - left[1]) * (value - low) / max(1e-9, high - low))
        if prior:
            line(prior[0], prior[1], x, y, navy, 2)
        prior = (x, y)

    returns = [float(item["total_return_pct"]) for item in yearly]
    lower, upper = min(returns + [0]), max(returns + [0])
    zero = right[3] - int((right[3] - right[1]) * (0 - lower) / max(1e-9, upper - lower))
    line(right[0], zero, right[2], zero, color("5F6B76"), 1)
    slot = (right[2] - right[0]) / len(returns)
    for index, value in enumerate(returns):
        x0 = int(right[0] + slot * index + slot * 0.18)
        x1 = int(right[0] + slot * (index + 1) - slot * 0.18)
        y = right[3] - int((right[3] - right[1]) * (value - lower) / max(1e-9, upper - lower))
        rect(x0, min(y, zero), x1, max(y, zero) + 1, teal if value >= 0 else red)

    raw = bytearray()
    stride = width * 3
    for y in range(height):
        raw.append(0)
        raw.extend(pixels[y * stride : (y + 1) * stride])

    def chunk(kind: bytes, data: bytes) -> bytes:
        return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)

    payload = b"\x89PNG\r\n\x1a\n"
    payload += chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
    payload += chunk(b"IDAT", zlib.compress(bytes(raw), 9))
    payload += chunk(b"IEND", b"")
    CHART.write_bytes(payload)


def build() -> Path:
    OUT.mkdir(parents=True, exist_ok=True)
    audit, yearly, equity, comparison = load_data()
    make_chart(yearly, equity)
    metrics = audit["max20"]

    doc = Document()
    style_document(doc)
    add_header_footer(doc)

    # Memo-style cover.
    add_label(doc, "Decision memorandum · 2026-08-11")
    p = doc.add_paragraph(style="Title")
    set_run_font(p.add_run("严格单策略切换\n+ 弱势横盘现金门"), size=26, color=NAVY, bold=True)
    p = doc.add_paragraph()
    set_run_font(p.add_run("平台接入说明、回测结论与设计依据"), size=15, color=BLUE, bold=True)
    p.paragraph_format.space_after = Pt(14)
    add_callout(
        doc,
        "最终决定",
        "暂时冻结使用20只持仓版本。总控在五个子策略与现金之间只允许一个生效；箱体/区间反转不进入默认路由，弱势节点改用小市值反转，极弱横盘则直接现金。",
    )
    cards = doc.add_table(rows=2, cols=3)
    set_table_fixed(cards, [5.73, 5.73, 5.73])
    remove_table_borders(cards)
    card_values = [
        ("+405.20%", "累计收益"),
        ("55.95%", "卖出批次胜率"),
        ("11.23%", "最大回撤"),
        ("2.104", "盈利因子 PF"),
        ("+2.94%", "2022–2024"),
        ("20只", "最大同时持仓"),
    ]
    for cell, (value, label) in zip([cell for row in cards.rows for cell in row.cells], card_values):
        set_cell_shading(cell, PALE)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        set_run_font(p.add_run(value + "\n"), size=17, color=TEAL, bold=True)
        set_run_font(p.add_run(label), size=8.8, color=GRAY)
    doc.add_paragraph()
    add_body(doc, "报告口径：2018-01-02 至 2026-08-07；初始资金20万元；前一交易日生成信号、下一可交易日执行；佣金0.025%（最低5元）、滑点5bp，卖出印花税按历史税率计入。")
    add_body(doc, "重要边界：这些是历史回放结果，不是未来收益承诺。2018–2026全区间参与了方案筛选，因此不能把它误称为完全独立的样本外验证。")
    doc.add_page_break()

    doc.add_heading("1. 先给结论：为什么选它", level=1)
    add_body(doc, "本次选择严格遵守用户给定优先级：收益率 > 胜率 > 回撤 > PF > 其他。按这个排序，20只版本比18只版本多取得约14.78个百分点累计收益，虽然回撤高0.42个百分点、PF略低，但没有改变第一优先级，因此最终选择20只版本。")
    add_table(
        doc,
        ["候选", "累计收益", "胜率", "最大回撤", "PF", "2022–2024"],
        [
            ["20只（采用）", "+405.20%", "55.95%", "11.23%", "2.104", "+2.94%"],
            ["18只（均衡备选）", "+390.42%", "56.21%", "10.81%", "2.145", "+2.91%"],
        ],
        [3.2, 2.8, 2.6, 2.8, 2.4, 3.2],
    )
    add_callout(doc, "选择不是“全面碾压”", "18只版本的胜率、回撤和PF稍好；20只版本被选中，只因为你的排序把累计收益放在第一位。若目标以后改成更平滑的净值，18只仍是合理备选。", color="FFF6E3", accent=GOLD)
    doc.add_heading("2. 实验过程与关键修正", level=1)
    add_numbered(
        doc,
        [
            "先以抱团动量、小市值反转、趋势回调、快速突破、横盘轮动五个源策略建立分层路由，并强制任一交易日只能持有一个源策略。",
            "修复日期错配：A500的20日收益和横盘信号按交易日期重新对齐，禁止直接用数组位置拼接。旧实现存在约732个交易日的起点偏移风险，修复后才允许比较结果。",
            "在2022–2024弱势横盘段，分别测试箱体策略覆盖与直接现金覆盖。箱体覆盖只有1批真实买入，提升主要来自“少做”，因此选择逻辑更简单、结果略好的现金门。",
            "对持仓上限18与20进行完整交易回放，核对成交、费用、T+1/涨跌停可交易性、强制换仓以及多策略重叠天数。",
            "最终审计确认：最大同时持有策略数为1，多策略同时持仓为0天；路由变化时存在18个因旧仓未清完而阻止新策略买入的交易日。",
        ],
    )
    doc.add_page_break()
    comparison_labels = {
        "corrected_five_strategy_reference": "修正后五策略基线",
        "best_box_gate": "最佳箱体门",
        "best_cash_gate": "最佳现金门",
    }
    add_table(
        doc,
        ["方案", "累计收益", "胜率", "回撤", "PF", "2022–2024"],
        [[comparison_labels.get(row["name"], row["name"]), f"{float(row['total_return_pct']):+.2f}%", f"{float(row['win_rate_pct']):.2f}%", f"{float(row['drawdown_pct']):.2f}%", f"{float(row['profit_factor']):.3f}", f"{float(row['focus_2022_2024_return_pct']):+.2f}%"] for row in comparison[:3]],
        [5.1, 2.5, 2.3, 2.2, 2.0, 3.0],
    )
    doc.add_heading("3. 总策略怎样做决定", level=1)
    add_body(doc, "总控不是把五个策略混在一起，也不是同时给它们分仓。它每天只输出一个目标：抱团、趋势、快速突破、横盘轮动、小市值反转，或者100%现金。普通切换需要连续3个交易日确认；系统性熊市、隐藏过渡和弱势横盘现金门属于风险状态，确认后强制执行。")
    flow = [
        ("① 三态总控", "慢熊 / 隐藏过渡先判定；命中则现金"),
        ("② 微观信号", "新高集中度、成交集中度、市场宽度、小盘相对强弱"),
        ("③ 分层优先级", "强牛与震荡分别映射到一个子策略"),
        ("④ 弱势现金门", "震荡且A500低于MA250至少2%，连续5日"),
        ("⑤ 严格执行", "撤旧单 → 清旧仓 → 确认清空 → 才允许新买单"),
    ]
    add_table(doc, ["步骤", "直白解释"], [[a, b] for a, b in flow], [4.2, 13.0])
    doc.add_heading("3.1 冻结后的路由表", level=2)
    add_table(
        doc,
        ["市场层", "先看什么", "唯一目标策略", "这样设计的含义"],
        [
            ["系统熊市", "慢速熊市已确认", "现金", "不在单边下跌里比较哪种做多策略更能扛"],
            ["隐藏过渡", "熊市恢复仍未确认", "现金", "避免反弹一两天就误判为新趋势"],
            ["强牛默认", "未出现更高优先级信号", "抱团龙头动量", "牛市先抓流动性和20日动量最强的核心票"],
            ["强牛/抱团风险", "新高与成交过度集中，连续2日", "横盘轮动", "把“过度集中”当风险提示，而不是继续追最拥挤龙头"],
            ["强牛/小盘信号", "小盘相对大盘转强，连续3日", "趋势回调", "风格扩散时回到更广的趋势标的"],
            ["强牛/加速", "A500 20日≥6%，宽度≥50%", "快速突破", "只有指数和多数股票一起强，才允许更快的追突破策略"],
            ["震荡默认", "未出现覆盖信号", "趋势回调", "只做高质量回调，不机械追涨"],
            ["震荡/抱团风险", "集中度风险连续2日", "横盘轮动", "在少数票拉指数时转向分歧低吸"],
            ["震荡/弱势", "A500失守短期入场线", "小市值反转", "替换旧区间反转，做周频超跌与小盘风格修复"],
        ],
        [2.8, 4.2, 3.1, 7.1],
    )
    add_callout(doc, "一个看似反常的地方", "“抱团风险信号”触发后路由到横盘轮动，而强牛默认才使用抱团动量。原因是这个信号测的是拥挤过度，而不是抱团刚开始；继续追龙头会把风险集中在最拥挤的位置。")

    doc.add_heading("4. 五个子策略为什么这样设计", level=1)
    doc.add_heading("4.1 抱团龙头动量", level=2)
    add_body(doc, "A500只能告诉我们大盘龙头指数在涨，不能告诉我们上涨是否只集中在最头部20家公司。因此这里必须加入微观抱团指标：60日新高股票占比、新高市值中大市值前100的占比、全市场站上MA20的比例、成交额前10集中度，以及大盘股20日收益的分化程度。")
    add_bullets(doc, ["信号成立需要“新高很少但高度集中”，并且四项检查至少满足三项。", "组合每周在成交额前100中，选择20日动量最强的8只；单只目标约11.875%。", "最高收盘回撤8%、连续3日跌出成交额前50、或抱团状态瓦解时退出。"])
    doc.add_heading("4.2 小市值反转（替换旧区间反转）", level=2)
    add_body(doc, "2023的主要问题不是一个稳定箱体，而是指数不涨、主题快速轮换、趋势刚形成就被打断。固定箱体上下轨容易因为结构变化而失效；小市值反转直接使用横截面相对位置，更适合捕捉“跌得多、体量小、流动性仍够”的周频修复。")
    add_bullets(doc, ["主板、非ST、2～100元、20日均成交额至少3000万元。", "取流通市值后10%，再选近5日跌幅最大的20只；周频95%总仓位等权。", "离开周频目标池、路由变化、系统熊市或现金门触发即退出。"])
    doc.add_heading("4.3 趋势回调", level=2)
    add_body(doc, "趋势策略不是每天追新高，而是等待上升结构中的回踩与量价确认。震荡时把原始质量门槛提高到108，强牛连续确认后仍沿用103门槛；TP1后用盘尾MA5管理利润，避免过早固定止盈。")
    doc.add_heading("4.4 快速突破", level=2)
    add_body(doc, "快速策略只在A500 20日涨幅至少6%且市场宽度至少50%时启用。两道条件分别回答“指数是否足够快”和“上涨是否足够普遍”，可以减少震荡市假突破反复打脸。")
    doc.add_heading("4.5 横盘轮动", level=2)
    add_body(doc, "横盘轮动在40日区间下沿寻找分歧低吸，要求回撤、量比、涨幅和价格质量同时处于适中区间；TP1卖出80%，剩余仓位看区间上沿。它与被淘汰的箱体策略不同：前者是已有且经过连续回放的情绪轮动源，后者是为2023提出的新增覆盖层。")
    doc.add_heading("5. 为什么弱势门选择现金，而不是箱体", level=1)
    add_body(doc, "测试条件是：仅在震荡层，A500收盘相对MA250不高于-2%，20日涨幅不超过8%，市场宽度上限设为100%，连续5日确认。最后一项宽度条件实际上没有筛选作用——任何合法宽度都不超过100%。真正起作用的是长期均线偏弱、非快速反弹、震荡层和5日确认。")
    add_table(
        doc,
        ["覆盖方式", "累计收益", "胜率", "回撤", "PF", "2022–2024", "有效行为"],
        [
            ["箱体覆盖", "+404.79%", "55.86%", "11.24%", "2.102", "+2.79%", "仅1批箱体买入"],
            ["现金覆盖（采用）", "+405.20%", "55.95%", "11.23%", "2.104", "+2.94%", "8个交易日现金门"],
        ],
        [3.3, 2.4, 2.2, 2.1, 1.8, 2.5, 3.0],
    )
    add_body(doc, "两者结果非常接近，但现金门在所有核心指标上略好，规则更少、行为更可解释，而且不会为一次买入专门养一套复杂箱体参数。因此箱体策略留在研究目录，不进入默认自动路由。")
    doc.add_heading("5.1 现金门实际何时触发", level=2)
    add_table(
        doc,
        ["日期", "原目标", "新目标", "原因"],
        [
            ["2022-01-13", "趋势回调", "现金", "A500低于MA250 2.23%，弱势门提前停手"],
            ["2022-01-17", "现金", "现金", "慢速系统性熊市接管"],
            ["2024-06-17", "小市值反转", "现金", "A500低于MA250 3.02%，弱势门提前停手"],
            ["2024-06-25", "现金", "现金", "慢速系统性熊市接管"],
        ],
        [2.8, 2.8, 2.4, 9.2],
    )
    add_callout(doc, "不要把8天误读成“只空仓8天”", "8天是弱势横盘提前现金门本身的触发天数；之后若慢速系统熊市确认，现金状态由慢熊规则继续接管。它的价值是比慢熊确认更早停手。", color="FFF6E3", accent=GOLD)

    doc.add_heading("6. 严格单策略到底有多严格", level=1)
    add_body(doc, "平台旧逻辑只撤销旧挂单，已有仓位继续按原策略退出，这会造成一段时间同时持有两个策略。现在严格组合改为以下顺序：")
    add_bullets(doc, ["第一步｜路由确认变化后，立即撤销全部旧自动买入挂单。", "第二步｜在每只旧策略持仓的下一根可交易日K线开盘尝试卖出；T+1或跌停无法卖出时继续等待。", "第三步｜只要仍有不属于目标策略的自动仓位，就阻止目标策略创建任何新买单。", "第四步｜旧自动仓清空后，才允许目标策略的新扫描结果进入条件单。", "第五步｜切到现金时不生成任何买单；手动模拟仓位不被总控自动清理。"])
    add_body(doc, "这套语义与历史严格回放一致：559批强制卖出，18个交易日因旧仓未清空而禁止新策略开仓，跳过2笔买入；最大同时持有策略数1，多策略重叠0天。")

    doc.add_heading("7. 平台已经接入了什么", level=1)
    add_table(
        doc,
        ["模块", "接入内容", "用户可见结果"],
        [
            ["冻结参数", "20只、普通切换3日、抱团2日、小盘3日、现金门5日", "同日重复扫描不会把确认天数加速"],
            ["全市场信号", "使用已收盘日K按日期对齐计算宽度、集中度和小盘相对收益", "A500与全市场微观信号同时展示"],
            ["组合选股", "抱团8只；小市值反转20只；按组合目标比例下单", "不再把组合策略伪装为普通单票规则"],
            ["订单/持仓", "撤旧单、次日开盘清旧仓、旧仓未清完阻止新买单", "现金态不生成待触发买单"],
            ["面板", "总策略卡、抱团卡、小市值卡、当前自动子策略与切换说明", "能看懂当前为什么是某个子策略或现金"],
            ["配置迁移", "默认配置切到strict_single_cash_gate_405并将上限迁移为20", "重启平台后自动启用冻结总策略"],
        ],
        [3.0, 8.1, 6.1],
    )
    add_callout(doc, "安全边界", "平台仍是本机SQLite模拟交易，不会向任何真实券商发送委托。严格切换只自动管理带有策略标签的自动仓位；手动测试仓位保持由用户处理。")

    doc.add_heading("8. 回测结果", level=1)
    doc.add_picture(str(CHART), width=Cm(17.1))
    p = doc.add_paragraph("图1｜净值与逐年收益。2026截至08-07，并非完整自然年。")
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    set_run_font(p.runs[0], size=8.5, color=GRAY)
    add_table(
        doc,
        ["年份", "收益", "胜率", "最大回撤", "PF", "卖出批次", "平均仓位"],
        [[item["label"], f"{float(item['total_return_pct']):+.2f}%", f"{float(item['realized_exit_win_rate_pct']):.2f}%", f"{float(item['max_drawdown_pct']):.2f}%", f"{float(item['realized_profit_factor']):.3f}", str(item["sell_batches"]), f"{float(item['average_exposure_pct']):.1f}%"] for item in yearly],
        [2.0, 2.4, 2.4, 2.6, 2.0, 2.5, 2.8],
    )
    add_body(doc, "2022的100%胜率只来自3个卖出批次，样本极小，不能据此断言策略在熊市里“胜率完美”；PF显示为0也同样是统计口径在极少亏损/盈利批次下的结果。2023仍亏损1.98%、胜率39.29%、PF 0.698，说明现金门只减少了一部分伤害，没有解决快速轮动的全部难题。")

    doc.add_heading("9. 为什么2023仍会亏，以及现在改善了什么", level=1)
    add_bullets(doc, ["指数缺少持续方向，趋势回调与突破信号容易刚入场就反转。", "题材轮动速度快于日线确认，3日确认能减少噪声，却也会错过很短的热点。", "真正赚钱的股票高度分散或集中在很小的主题，A500上涨与候选池净值可能背离。", "小市值反转只在小盘相对大盘转强并满足弱势节点时启用，不会在系统性熊市里无条件抄底。", "现金门把最弱的8个震荡日提前切走，使2022–2024从修正前五策略的-4.31%改善到+2.94%。"])
    add_callout(doc, "仍需接受的事实", "2023单年仍为-1.98%。如果把目标改成“每年都不能亏”，很容易通过专门贴合2023去过拟合；本版本选择的是降低伤害并保留长期收益，而不是伪造一条年年向上的曲线。", color="FCECEC", accent=RED)

    doc.add_heading("10. 风险、过拟合与上线边界", level=1)
    add_table(
        doc,
        ["风险", "为什么重要", "处理方式"],
        [
            ["全样本筛选", "2018–2026参与了路由和现金门比较", "冻结参数，不再用2026继续微调；后续只做前向记录"],
            ["幸存者偏差", "当前主板股票池可能缺少历史退市/ST标的", "报告不把结果当成可复制承诺；继续维护历史成分股缓存"],
            ["实时市值代理差异", "平台用当日快照的流通市值，历史回测用历史因子", "面板标注为实时代理；不宣称逐笔完全相同"],
            ["涨跌停/T+1", "旧仓可能无法在切换日立即卖出", "阻止新策略买入，直到旧自动仓实际清空"],
            ["极致抱团", "A500上涨但非抱团策略可能不赚钱", "保留新高集中度、成交集中度、宽度和分化指标"],
            ["交易容量", "小市值20只与成交额约束仍可能有冲击成本", "最低20日均成交额3000万元；模拟已计5bp滑点但真实冲击可能更高"],
        ],
        [3.2, 6.3, 7.7],
    )
    add_body(doc, "建议从现在起把2026-08-11之后视为真正前向观察区：不因一两个月表现更改阈值，只记录路由、目标池、未成交原因、滑点和净值背离。至少积累一个完整市场阶段后，再决定是否解冻。")

    doc.add_heading("11. 验收与运行清单", level=1)
    add_bullets(doc, ["平台默认策略显示“严格单策略切换 + 弱势门现金”，最大持仓显示20只。", "面板能看到抱团龙头动量、小市值反转两张新增子策略卡；旧箱体/区间反转不在自动选择列表。", "同一个交易日重复扫描，不增加连续确认天数。", "路由改变后旧自动挂单被撤销；旧策略自动仓未清空时，新策略条件单数量保持0。", "切到现金时扫描可以继续更新状态，但不会创建买入条件单。", "T+1或跌停导致旧仓无法卖出时，事件日志显示阻塞原因，并继续禁止新策略买入。", "手动模拟持仓不会被严格总控误卖。", "回归测试：112项全部通过；网页JavaScript语法检查通过。"])

    doc.add_heading("12. 最终建议", level=1)
    add_body(doc, "按当前目标，采用20只严格单策略切换 + 弱势横盘现金门版本是合理的：它在给定优先级下收益最高，同时保持55.95%胜率、11.23%最大回撤和2.104 PF；更重要的是，它把“什么时候不做”写成了可审计规则。")
    add_body(doc, "暂时不要再调参数。下一步最有价值的工作不是继续挖历史最优点，而是让平台前向运行，检查路由信号与真实可成交结果是否一致。等有了新的、从未参与筛选的数据，再讨论解冻——这次可别又被漂亮曲线拐跑啦。")
    add_callout(doc, "一句话版本", "强牛抓核心，普涨加速才做快速突破；震荡优先高质量回调，弱势用小市值周频反转；再弱就现金。任何时候只持有一个自动策略。")

    doc.add_page_break()
    doc.add_heading("附录 A｜冻结参数", level=1)
    add_table(
        doc,
        ["参数", "冻结值", "作用"],
        [
            ["最大持仓", "20只", "按收益优先选择的版本"],
            ["普通路由确认", "3个交易日", "避免频繁来回切换"],
            ["抱团信号确认", "2个交易日", "较快识别集中度风险"],
            ["小盘风格确认", "3个交易日", "避免单日小盘脉冲"],
            ["强牛加速", "A500 20日≥6%且宽度≥50%", "只在普涨快市启用快速突破"],
            ["现金门", "震荡；A500/MA250≤-2%；20日≤8%；连续5日", "慢熊确认前提前停手"],
            ["小市值组合", "20只；95%等权；周频", "替换旧区间反转"],
            ["抱团组合", "8只；95%等权；周频", "跟踪高流动性龙头"],
        ],
        [4.2, 5.1, 8.0],
    )
    doc.core_properties.title = "严格单策略切换 + 弱势横盘现金门：平台接入与回测报告"
    doc.core_properties.subject = "PA Rule Engine 冻结策略决策备忘录"
    doc.core_properties.author = "Codex"
    doc.core_properties.keywords = "量化, 严格单策略, 弱势现金门, A500, 回测"
    doc.save(DOCX)
    return DOCX


if __name__ == "__main__":
    print(build())
