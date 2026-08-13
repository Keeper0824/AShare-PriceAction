from __future__ import annotations

import json
import sqlite3
from datetime import date
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION_START
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH, WD_BREAK
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Inches, Pt, RGBColor
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[1]
OUT_DIR = ROOT / "docs"
OUT_PATH = OUT_DIR / "PA量化平台完整说明书_2026-08-13.docx"
FIGURE_PATH = OUT_DIR / "平台自动策略状态机.png"
DB_PATH = ROOT / "data" / "paper_trading.db"

# compact_reference_guide resolved tokens, with a named CJK font override.
PAGE_WIDTH_DXA = 12240
PAGE_HEIGHT_DXA = 15840
CONTENT_WIDTH_DXA = 9360
TABLE_INDENT_DXA = 120
FONT = "Microsoft YaHei"
FONT_EN = "Arial"
INK = "243746"
NAVY = "17324D"
BLUE = "286A8E"
TEAL = "0F8B8D"
PURPLE = "6657D9"
GOLD = "A86F12"
RED = "B64949"
GRAY = "66727E"
PALE_BLUE = "E8EEF5"
PALE_TEAL = "E7F5F3"
PALE_GOLD = "FFF4D8"
PALE_RED = "FBEAEA"
LIGHT = "F5F7F9"
WHITE = "FFFFFF"


def set_run_font(run, size=11, color=INK, bold=None, italic=None, name=FONT):
    run.font.name = name
    run._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), FONT_EN)
    run._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), FONT_EN)
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), name)
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor.from_string(color)
    if bold is not None:
        run.bold = bold
    if italic is not None:
        run.italic = italic


def set_cell_shading(cell, color: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), color)


def set_cell_margins(cell, top=80, bottom=80, start=120, end=120):
    tc_pr = cell._tc.get_or_add_tcPr()
    tc_mar = tc_pr.find(qn("w:tcMar"))
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for edge, value in (("top", top), ("bottom", bottom), ("start", start), ("end", end)):
        node = tc_mar.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            tc_mar.append(node)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")


def set_repeat_header(row):
    tr_pr = row._tr.get_or_add_trPr()
    marker = OxmlElement("w:tblHeader")
    marker.set(qn("w:val"), "true")
    tr_pr.append(marker)


def prevent_row_split(row):
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))


def set_table_geometry(table, widths_dxa: list[int], indent_dxa=TABLE_INDENT_DXA):
    total = sum(widths_dxa)
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.LEFT
    tbl_pr = table._tbl.tblPr
    for tag_name, attrs in (
        ("w:tblW", {"w:w": str(total), "w:type": "dxa"}),
        ("w:tblInd", {"w:w": str(indent_dxa), "w:type": "dxa"}),
        ("w:tblLayout", {"w:type": "fixed"}),
    ):
        node = tbl_pr.find(qn(tag_name))
        if node is None:
            node = OxmlElement(tag_name)
            tbl_pr.append(node)
        for key, value in attrs.items():
            node.set(qn(key), value)
    grid = table._tbl.tblGrid
    for child in list(grid):
        grid.remove(child)
    for width in widths_dxa:
        col = OxmlElement("w:gridCol")
        col.set(qn("w:w"), str(width))
        grid.append(col)
    for row in table.rows:
        prevent_row_split(row)
        for idx, cell in enumerate(row.cells):
            width = widths_dxa[min(idx, len(widths_dxa) - 1)]
            tc_pr = cell._tc.get_or_add_tcPr()
            tc_w = tc_pr.find(qn("w:tcW"))
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                tc_pr.append(tc_w)
            tc_w.set(qn("w:w"), str(width))
            tc_w.set(qn("w:type"), "dxa")
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margins(cell)


def set_table_borders(table, color="D5DCE3", size="4"):
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "single")
        node.set(qn("w:sz"), size)
        node.set(qn("w:color"), color)


def remove_table_borders(table):
    tbl_pr = table._tbl.tblPr
    borders = tbl_pr.find(qn("w:tblBorders"))
    if borders is None:
        borders = OxmlElement("w:tblBorders")
        tbl_pr.append(borders)
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        node = borders.find(qn(f"w:{edge}"))
        if node is None:
            node = OxmlElement(f"w:{edge}")
            borders.append(node)
        node.set(qn("w:val"), "nil")


def add_field(run, instruction: str):
    begin = OxmlElement("w:fldChar")
    begin.set(qn("w:fldCharType"), "begin")
    instr = OxmlElement("w:instrText")
    instr.set(qn("xml:space"), "preserve")
    instr.text = instruction
    separate = OxmlElement("w:fldChar")
    separate.set(qn("w:fldCharType"), "separate")
    text = OxmlElement("w:t")
    text.text = "1"
    end = OxmlElement("w:fldChar")
    end.set(qn("w:fldCharType"), "end")
    for node in (begin, instr, separate, text, end):
        run._r.append(node)


def style_document(doc: Document):
    section = doc.sections[0]
    section.page_width = Inches(8.5)
    section.page_height = Inches(11)
    section.top_margin = Inches(1)
    section.bottom_margin = Inches(1)
    section.left_margin = Inches(1)
    section.right_margin = Inches(1)
    section.header_distance = Inches(0.492)
    section.footer_distance = Inches(0.492)

    normal = doc.styles["Normal"]
    normal.font.name = FONT
    normal._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), FONT)
    normal._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), FONT_EN)
    normal._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), FONT_EN)
    normal.font.size = Pt(11)
    normal.font.color.rgb = RGBColor.from_string(INK)
    normal.paragraph_format.space_before = Pt(0)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.25

    tokens = {
        "Title": (28, NAVY, 0, 8),
        "Subtitle": (14, BLUE, 0, 8),
        "Heading 1": (16, NAVY, 18, 10),
        "Heading 2": (13, BLUE, 14, 7),
        "Heading 3": (12, TEAL, 10, 5),
    }
    for name, (size, color, before, after) in tokens.items():
        style = doc.styles[name]
        style.font.name = FONT
        style._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), FONT)
        style._element.get_or_add_rPr().rFonts.set(qn("w:ascii"), FONT_EN)
        style._element.get_or_add_rPr().rFonts.set(qn("w:hAnsi"), FONT_EN)
        style.font.size = Pt(size)
        style.font.color.rgb = RGBColor.from_string(color)
        style.font.bold = name != "Subtitle"
        style.paragraph_format.space_before = Pt(before)
        style.paragraph_format.space_after = Pt(after)
        style.paragraph_format.keep_with_next = True
    for name in ("List Bullet", "List Number"):
        style = doc.styles[name]
        style.font.name = FONT
        style._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), FONT)
        style.font.size = Pt(11)
        style.paragraph_format.left_indent = Inches(0.375)
        style.paragraph_format.first_line_indent = Inches(-0.188)
        style.paragraph_format.space_after = Pt(4)
        style.paragraph_format.line_spacing = 1.25


def add_header_footer(doc: Document):
    for section in doc.sections:
        header = section.header
        table = header.add_table(rows=1, cols=2, width=Inches(6.5))
        set_table_geometry(table, [5900, 3460], indent_dxa=0)
        remove_table_borders(table)
        p = table.cell(0, 0).paragraphs[0]
        set_run_font(p.add_run("PA RULE PILOT  /  平台完整说明书"), size=8.5, color=BLUE, bold=True)
        p = table.cell(0, 1).paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        set_run_font(p.add_run("严格单策略切换 · 本地模拟版"), size=8.5, color=GRAY)
        footer = section.footer
        p = footer.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        set_run_font(p.add_run("第 "), size=8.5, color=GRAY)
        field_run = p.add_run()
        set_run_font(field_run, size=8.5, color=GRAY)
        add_field(field_run, "PAGE")
        set_run_font(p.add_run(" 页"), size=8.5, color=GRAY)


def add_para(doc: Document, text: str, *, bold_prefix: str | None = None, color=INK, size=11,
             align=None, italic=False, keep=False):
    p = doc.add_paragraph()
    if align is not None:
        p.alignment = align
    p.paragraph_format.keep_together = keep
    if bold_prefix and text.startswith(bold_prefix):
        set_run_font(p.add_run(bold_prefix), size=size, color=NAVY, bold=True)
        set_run_font(p.add_run(text[len(bold_prefix):]), size=size, color=color, italic=italic)
    else:
        set_run_font(p.add_run(text), size=size, color=color, italic=italic)
    return p


def add_bullets(doc: Document, items: list[str]):
    for item in items:
        p = doc.add_paragraph(style="List Bullet")
        set_run_font(p.add_run(item))


def add_numbered(doc: Document, items: list[str]):
    for item in items:
        p = doc.add_paragraph(style="List Number")
        set_run_font(p.add_run(item))


def add_callout(doc: Document, title: str, body: str, *, fill=PALE_TEAL, accent=TEAL):
    table = doc.add_table(rows=1, cols=2)
    set_table_geometry(table, [180, 9180])
    remove_table_borders(table)
    set_cell_shading(table.cell(0, 0), accent)
    set_cell_shading(table.cell(0, 1), fill)
    p = table.cell(0, 1).paragraphs[0]
    p.paragraph_format.space_after = Pt(2)
    set_run_font(p.add_run(title + "\n"), size=10.5, color=NAVY, bold=True)
    set_run_font(p.add_run(body), size=10, color=INK)
    spacer = doc.add_paragraph()
    spacer.paragraph_format.space_after = Pt(0)
    spacer.paragraph_format.line_spacing = 0.4


def add_table(doc: Document, headers: list[str], rows: list[list[str]], widths_dxa: list[int],
              *, font_size=9.2, first_left=True):
    table = doc.add_table(rows=1, cols=len(headers))
    set_table_geometry(table, widths_dxa)
    set_table_borders(table)
    for idx, header in enumerate(headers):
        cell = table.cell(0, idx)
        set_cell_shading(cell, NAVY)
        p = cell.paragraphs[0]
        p.alignment = WD_ALIGN_PARAGRAPH.CENTER
        set_run_font(p.add_run(header), size=9.2, color=WHITE, bold=True)
    set_repeat_header(table.rows[0])
    prevent_row_split(table.rows[0])
    for row_idx, values in enumerate(rows):
        cells = table.add_row().cells
        prevent_row_split(table.rows[-1])
        for idx, value in enumerate(values):
            if row_idx % 2 == 1:
                set_cell_shading(cells[idx], LIGHT)
            p = cells[idx].paragraphs[0]
            p.alignment = WD_ALIGN_PARAGRAPH.LEFT if first_left and idx == 0 else WD_ALIGN_PARAGRAPH.CENTER
            p.paragraph_format.space_after = Pt(0)
            set_run_font(p.add_run(str(value)), size=font_size)
    doc.add_paragraph().paragraph_format.space_after = Pt(0)
    return table


def page_break(doc: Document):
    p = doc.add_paragraph()
    p.add_run().add_break(WD_BREAK.PAGE)


def add_title_page(doc: Document):
    for _ in range(4):
        add_para(doc, "", size=4)
    p = add_para(doc, "PA RULE PILOT", size=10, color=TEAL, align=WD_ALIGN_PARAGRAPH.CENTER)
    p.paragraph_format.space_after = Pt(20)
    p = doc.add_paragraph(style="Title")
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    set_run_font(p.add_run("量化策略平台完整说明书"), size=28, color=NAVY, bold=True)
    p = doc.add_paragraph(style="Subtitle")
    p.alignment = WD_ALIGN_PARAGRAPH.CENTER
    set_run_font(p.add_run("策略为什么这样选、何时切换，以及模拟订单如何执行"), size=14, color=BLUE)
    p.paragraph_format.space_after = Pt(24)
    add_callout(
        doc,
        "当前生产基线",
        "自动总策略：严格单策略切换 + 弱势风险门；子策略包括抱团龙头动量、小市值反转、趋势回调、横盘轮动和快速突破。任意时点只允许一个自动目标策略；风险过高时显示“存在熊市风险”。",
        fill=PALE_BLUE,
        accent=PURPLE,
    )
    add_para(doc, "版本 2.1  ·  2026-08-13", size=11, color=NAVY, align=WD_ALIGN_PARAGRAPH.CENTER, keep=True)
    add_para(doc, "基于当前代码、配置、模拟账户数据库及最新完整期/重点期验证报告编制", size=9.5, color=GRAY, align=WD_ALIGN_PARAGRAPH.CENTER, italic=True)
    for _ in range(5):
        add_para(doc, "", size=4)
    add_para(doc, "仅用于本地模拟交易与研究复盘，不连接真实券商。", size=10, color=RED, align=WD_ALIGN_PARAGRAPH.CENTER)
    page_break(doc)


def add_contents(doc: Document):
    doc.add_heading("使用这本说明书", level=1)
    add_para(doc, "这份手册不是把按钮逐个念一遍，而是回答三个实际问题：系统看到什么、为什么选择某个策略、订单最后怎样成交。")
    add_table(
        doc,
        ["阅读目的", "建议章节"],
        [
            ["第一次使用平台", "第1、2、7、8章"],
            ["想看懂自动策略为什么切换", "第3、4、5章"],
            ["想理解五个子策略", "第6章"],
            ["担心挂单、成交和T+1", "第8章"],
            ["想修改风险参数", "第9章"],
            ["想判断回测能否相信", "第10、11章"],
        ],
        [2500, 6860],
        font_size=10,
    )
    doc.add_heading("目录", level=2)
    add_numbered(doc, [
        "平台定位与安全边界",
        "平台整体工作流程",
        "自动总策略的设计理由",
        "市场状态怎样判断",
        "策略选择、优先级与确认计数",
        "五个子策略详解",
        "看板页面与日常操作",
        "模拟订单、成交与T+1",
        "仓位、换仓与风险控制",
        "回测证据与参数治理",
        "已知限制、故障排查与维护",
        "附录：冻结参数、当前快照与代码依据",
    ])
    page_break(doc)


def add_platform_overview(doc: Document):
    doc.add_heading("1. 平台定位与安全边界", level=1)
    add_para(doc, "PA Rule Pilot 是一个在本机运行的 A 股日K规则扫描与模拟交易平台。它把市场状态识别、全主板筛选、条件单、模拟撮合、持仓保护和绩效记录连成一条可追溯链路。")
    add_callout(doc, "一句话理解", "系统先判断市场适合哪一种打法，再只让这一种打法产生自动买单；如果环境差到不值得做多，就进入“存在熊市风险”。", fill=PALE_TEAL, accent=TEAL)
    add_callout(doc, "术语约定", "界面里的“存在熊市风险”在代码内部仍以 cash 表示。它不是资产类别建议，而是“停止创建新的自动买单，并按换仓保护处理旧自动仓”的运行状态。", fill=PALE_GOLD, accent=GOLD)
    doc.add_heading("1.1 它能做什么", level=2)
    add_bullets(doc, [
        "使用中证A500与全市场横截面数据判断牛市、震荡、慢熊、抱团程度、小盘相对强弱和市场宽度。",
        "从五个子策略中自动选择唯一运行策略，也允许关闭自动后手动选择单独策略。",
        "扫描沪深主板，排除ST、新股、流动性不足和涨跌停等不适合模拟执行的标的。",
        "创建普通限价单或方向明确的价格条件单，只在连续竞价时段根据实时快照模拟成交。",
        "执行T+1、100股整数倍、佣金、印花税、滑点、止损、止盈和换仓保护。",
        "保存模拟账户、订单、成交、系统日志、净值与当前策略状态。",
    ])
    doc.add_heading("1.2 它不能做什么", level=2)
    add_bullets(doc, [
        "不连接真实券商，不拥有实盘下单权限；所有成交只写入本机SQLite模拟数据库。",
        "实时行情来自网页Level-1快照，不是交易所逐笔，也不模拟真实排队顺序和冲击成本。",
        "不能从日K还原真实题材、竞价、封单、龙虎榜席位和游资主观判断。",
        "回测是历史条件下的模型结果，不是收益承诺；当前历史股票池仍存在幸存者偏差。",
    ])
    add_callout(doc, "安全红线", "不要因为界面显示“买入”“卖出”就把它当实盘。当前代码没有账户密钥、券商接口或真实委托通道。", fill=PALE_RED, accent=RED)


def add_workflow(doc: Document):
    doc.add_heading("2. 平台整体工作流程", level=1)
    add_numbered(doc, [
        "读取A500已收盘日K，更新慢熊状态与公开的牛市/震荡/熊市状态。",
        "扫描全部主板股票，并按同一数据截止日计算上涨宽度、新高集中度、成交集中度和大小盘相对强弱。",
        "自动总策略根据冻结优先级选择一个子策略，或进入“存在熊市风险”。",
        "对子策略生成的候选进行评分、流动性过滤、风险过滤和排序。",
        "自动交易开启时，把合格候选同步成待触发买单；扫描本身不会把扫描价当成交价。",
        "连续竞价时段每30秒读取实时价格，只有达到委托规则才模拟成交。",
        "成交后按T+1、保护价、盈利目标、MA5退出或策略换仓规则管理持仓。",
        "订单、成交、账户净值与系统事件写入本地数据库，供看板和复盘使用。",
    ])
    add_callout(doc, "数据时序原则", "策略判断只使用当时已经收盘的数据；一个交易日收盘后形成的市场状态用于控制下一可交易日。未完成K线只用于实时估值和条件触发，不反向污染日K策略判断。", fill=PALE_BLUE, accent=BLUE)
    doc.add_heading("2.1 自动检查时间", level=2)
    add_table(doc, ["时点", "系统动作", "会不会成交"], [
        ["工作日09:10–09:30", "自动执行一次全市场扫描、市场状态和策略检查", "不会；等待09:30后价格触发"],
        ["连续竞价时段", "每30秒刷新持仓与待成交订单", "满足规则时可以模拟成交"],
        ["14:45附近", "检查趋势策略MA5保护退出", "仅在可交易时段执行"],
        ["工作日15:10以后", "自动执行一次收盘后状态与策略检查", "不会把收盘扫描直接当成交"],
        ["发现新的已收盘日K", "自动交易开启时补做扫描", "生成新条件单，仍等待后续行情"],
    ], [1900, 5260, 2200], font_size=9.2)


def add_rationale(doc: Document):
    doc.add_heading("3. 自动总策略的设计理由", level=1)
    add_para(doc, "单一做多策略不可能同时适合强牛、快速轮动、极端抱团和慢熊。总策略的任务不是预测每一天涨跌，而是减少“策略与环境错配”：该追随时追随，该低吸时低吸，该停手时停手。")
    add_table(doc, ["设计问题", "采用的答案", "为什么"], [
        ["为什么只能同时用一个策略", "严格单策略路由", "避免多套策略同时加仓，把同一种市场风险重复买入；也让绩效归因更清楚。"],
        ["为什么用A500", "作为大盘龙头与中期趋势代理", "覆盖行业龙头且历史较完整，适合判断大盘结构；但不能代替微观抱团指标。"],
        ["为什么还要全市场指标", "宽度、新高集中度、成交集中度、大小盘强弱", "A500上涨可能只由极少数权重股推动，指数强不等于多数策略有赚钱环境。"],
        ["为什么有确认天数", "2日、3日或5日缓冲", "避免一天脉冲导致来回换挡；计数按已收盘交易日推进。"],
        ["为什么有风险门", "慢熊与弱势横盘两层停手", "慢熊确认较稳但较慢；弱势门用MA250偏离提前减少2022–2024类磨损。"],
        ["为什么保留手动模式", "关闭自动后可直接运行单个子策略", "便于研究、对照和人工判断，但推荐栏仍由同一套总策略大脑计算。"],
    ], [2100, 2650, 4610], font_size=9.0)
    add_callout(doc, "为什么现在采用18只", "当前生产基线改为最多18只持仓。它是在收益、胜率、回撤与资金分散之间更均衡的稳定版本，也能降低20只版本中边缘候选占用资金的概率。后续回测和本文参数均按18只口径解释。", fill=PALE_GOLD, accent=GOLD)
    doc.add_heading("3.1 为什么不是看到抱团信号就买抱团龙头", level=2)
    add_para(doc, "代码里的 crowd 信号代表“拥挤已经过度”，不是“抱团刚开始”。强牛默认会用抱团龙头动量；但当新高和成交过度集中且连续确认后，路由反而切到横盘轮动，目的是避开最拥挤的追高位置。这个命名很容易误解，所以必须把“抱团环境”和“抱团风险信号”分开。")


def draw_state_machine(path: Path):
    width, height = 1800, 1230
    img = Image.new("RGB", (width, height), "#F8FAFC")
    draw = ImageDraw.Draw(img)
    font_path = Path(r"C:\Windows\Fonts\msyh.ttc")
    bold_path = Path(r"C:\Windows\Fonts\msyhbd.ttc")
    title = ImageFont.truetype(str(bold_path if bold_path.exists() else font_path), 44)
    head = ImageFont.truetype(str(bold_path if bold_path.exists() else font_path), 30)
    body = ImageFont.truetype(str(font_path), 25)
    small = ImageFont.truetype(str(font_path), 20)

    draw.text((70, 45), "自动总策略状态机（按已收盘交易日计算）", fill="#17324D", font=title)

    def box(x, y, w, h, label, detail, fill, outline):
        draw.rounded_rectangle((x, y, x+w, y+h), radius=24, fill=fill, outline=outline, width=4)
        draw.text((x+24, y+18), label, fill="#17324D", font=head)
        yy = y+64
        for line in detail.split("\n"):
            draw.text((x+24, yy), line, fill="#334A5A", font=small)
            yy += 32

    def arrow(x1, y1, x2, y2, label=""):
        draw.line((x1, y1, x2, y2), fill="#637381", width=5)
        import math
        angle = math.atan2(y2-y1, x2-x1)
        for delta in (2.6, -2.6):
            draw.line((x2, y2, x2+22*math.cos(angle+delta), y2+22*math.sin(angle+delta)), fill="#637381", width=5)
        if label:
            draw.text(((x1+x2)//2-60, (y1+y2)//2-32), label, fill="#5B6570", font=small)

    box(70, 170, 400, 150, "输入", "A500慢状态 + 已收盘日K\n全市场宽度/集中度/大小盘", "#E8EEF5", "#286A8E")
    box(610, 150, 460, 180, "最高优先级风险检查", "慢熊已确认，或处于隐藏过渡\n成立 → 立即进入“存在熊市风险”", "#FBEAEA", "#B64949")
    box(1260, 160, 450, 160, "市场分路", "风险未成立\n按已确认牛市状态分成牛市/震荡", "#F5F7F9", "#66727E")
    arrow(470, 245, 610, 240, "先检查")
    arrow(1070, 240, 1260, 240, "未命中")

    box(70, 455, 450, 225, "牛市路线", "牛市原始条件连续3日确认\n默认：抱团龙头动量\n拥挤风险→横盘轮动\n小盘扩散→趋势回调\n普涨加速→快速突破", "#E7F5F3", "#0F8B8D")
    box(675, 455, 470, 225, "震荡路线", "默认：趋势回调\n拥挤风险→横盘轮动\n小盘优势确认→趋势回调\n非横盘结构 + 短线弱\n→ 小市值反转", "#F1EFFF", "#6657D9")
    box(1310, 455, 400, 225, "弱势横盘门", "仅震荡路线检查\nA500低于MA250至少2%\n且近20日涨幅不超过8%\n连续5日→存在熊市风险", "#FFF4D8", "#A86F12")
    arrow(1475, 320, 295, 455, "牛市")
    arrow(1495, 320, 910, 455, "震荡")
    arrow(1145, 565, 1310, 565, "再检查")

    box(590, 780, 620, 170, "普通换挡确认", "目标策略与当前策略不同 → 连续3个交易日后正式切换\n同一数据日重复扫描、开关自动模式都不增加计数", "#F5F7F9", "#66727E")
    arrow(295, 680, 700, 780)
    arrow(910, 680, 900, 780)
    arrow(1510, 680, 1110, 780, "风险门未命中")

    box(230, 1010, 570, 150, "严格换仓保护：开启", "撤旧买单 → 给旧自动仓安排退出\n旧仓清完后才允许新策略买入；与冻结回测一致", "#E8EEF5", "#286A8E")
    box(1000, 1010, 570, 150, "严格换仓保护：关闭", "撤旧买单 → 旧仓挂卖\n新策略用动态剩余预算同步挂买；手动仓不受影响", "#E7F5F3", "#0F8B8D")
    arrow(800, 950, 520, 1010)
    arrow(1000, 950, 1280, 1010)
    draw.text((70, 1188), "注：拥挤信号2日确认；小盘优势3日确认；普通目标策略再经过3日换挡确认。慢熊、隐藏过渡和已确认风险门会强制进入风险状态。", fill="#66727E", font=small)
    img.save(path)


def add_market_state(doc: Document):
    doc.add_heading("4. 市场状态怎样判断", level=1)
    add_para(doc, "市场判断分成两层：慢速风险层负责识别系统性熊市和恢复缓冲；公开三态层把复杂内部状态翻译为牛市、震荡、熊市。总策略再叠加全市场微观信号选择子策略。")
    doc.add_heading("4.1 慢速风险层", level=2)
    add_table(doc, ["内部状态", "主要条件", "对新仓的影响"], [
        ["正常", "未满足慢熊确认", "允许总策略继续选择子策略"],
        ["系统性熊市", "A500低于MA120、MA120下行、250日回撤至少12%；5日窗口内满足3日", "禁止自动新仓，显示熊市"],
        ["隐藏过渡", "熊市后MA60与短期斜率修复，但长期恢复尚未完成", "公开显示震荡，自动总策略仍进入风险状态"],
        ["脆弱恢复复发", "恢复后60日内中期结构再次恶化", "可更快回到系统性熊市"],
    ], [1700, 4800, 2860], font_size=9.2)
    doc.add_heading("4.2 牛市原始条件", level=2)
    add_bullets(doc, [
        "A500收盘价高于MA20，且MA20高于MA60。",
        "MA20相对5个交易日前的斜率至少+0.5%。",
        "A500近20日涨幅至少+4%。",
        "MA60不低于20个交易日前的MA60。",
        "上述原始条件连续3个已收盘交易日，牛市状态才锁定。",
    ])
    doc.add_heading("4.3 全市场微观指标", level=2)
    add_table(doc, ["指标", "直白解释", "用途"], [
        ["市场宽度", "收盘高于各自MA20的股票比例", "判断上涨是普涨还是只有少数权重股在涨"],
        ["新高比例", "接近60日新高的股票占比", "识别新高是否过少、上涨是否集中"],
        ["大市值新高占比", "新高股票总市值中，市值前100名贡献多少", "补足A500看不到的极端抱团风险"],
        ["前10成交占比", "成交额最大的10只股票占全市场多少", "识别资金是否过度挤在少数票"],
        ["大盘股收益分散度", "市值前300只近20日收益差异", "判断龙头之间是否高度分化"],
        ["小盘相对优势", "市值后20%与前20%的近20日中位收益差", "判断小盘风格是否开始占优"],
    ], [1800, 4200, 3360], font_size=9.0)
    add_callout(doc, "A500的边界", "A500仍是大盘龙头指数：极致抱团、纯微盘炒作或深度价值防御时会失真。因此代码没有只看指数，而是同时计算新高集中度、成交集中度、市场宽度和大小盘差。", fill=PALE_GOLD, accent=GOLD)


def add_routing(doc: Document):
    doc.add_heading("5. 策略选择、优先级与确认计数", level=1)
    shape = doc.add_picture(str(FIGURE_PATH), width=Inches(6.45))
    doc_pr = shape._inline.docPr
    doc_pr.set("name", "自动总策略状态机")
    doc_pr.set("descr", "从A500慢速风险与全市场指标出发，依次经过风险检查、牛市或震荡基础分路、普通换挡确认，并按严格换仓保护执行的流程图；三层环境错配保护另见5.4。")
    cap = doc.add_paragraph()
    cap.alignment = WD_ALIGN_PARAGRAPH.CENTER
    set_run_font(cap.add_run("图1  自动总策略基础状态机（环境错配保护另见5.4）"), size=9, color=GRAY, italic=True)
    doc.add_heading("5.1 路由优先级", level=2)
    add_table(doc, ["市场层", "先检查什么", "目标策略", "设计含义"], [
        ["系统熊市/隐藏过渡", "慢速风险层", "存在熊市风险", "不在单边下跌或恢复未确认时比较哪种做多策略更能扛"],
        ["强牛默认", "牛市已确认，未命中覆盖信号", "抱团龙头动量", "强牛先抓高流动性核心龙头"],
        ["强牛拥挤风险", "crowd连续2日", "横盘轮动", "拥挤已经过度，转向分歧低吸而不是继续追最挤的位置"],
        ["强牛小盘扩散", "small连续3日", "趋势回调", "风格扩散时回到覆盖面更广的趋势标的"],
        ["强牛普涨加速", "A500近20日≥6%，宽度≥50%", "快速突破", "指数与多数股票一起强，才允许更快的追突破"],
        ["震荡默认", "未命中覆盖信号", "趋势回调", "只做高质量回调，避免机械追涨"],
        ["震荡拥挤风险", "crowd连续2日", "横盘轮动", "少数票拉指数时转向下沿承接"],
        ["震荡小盘优势", "small连续3日", "趋势回调", "当前冻结代码仍让趋势回调承接该分支"],
        ["震荡短线弱", "非横盘结构、A500低于MA20，且small未锁定", "小市值反转", "偏弱震荡中尝试超跌小盘修复"],
        ["弱势横盘", "低于MA250至少2%且连续5日", "存在熊市风险", "比慢熊确认更早停手"],
    ], [1560, 2370, 1900, 3530], font_size=8.4)
    doc.add_heading("5.2 1/3、2/3到底怎样增加", level=2)
    add_bullets(doc, [
        "分母是该信号需要的连续交易日数；例如“等待趋势回调确认（2/3）”表示目标已连续出现2个已收盘交易日。",
        "计数按数据日期推进，不按点击次数推进。同一天反复扫描、关闭再打开自动模式，都不会多算一天。",
        "首次初始化会回放最近20个交易日，尽量恢复今天本应处于的1/3、2/3或已确认状态，而不是一律从1/3猜起。",
        "普通策略目标变化需要3日确认；抱团信号本身需2日，小盘信号需3日，弱势风险门需5日。",
        "慢熊、隐藏过渡、已确认弱势风险门属于强制状态，不再等待普通3日换挡。",
    ])
    add_callout(doc, "注意双层确认", "某些路径先确认环境信号，再确认最终目标策略。例如crowd先连续2日成立，若因此目标策略改变，普通路由还要连续3日才切换。界面可能同时显示多个缓冲计数，这不是重复计算。", fill=PALE_BLUE, accent=BLUE)
    doc.add_heading("5.3 自动关闭后推荐为什么仍不变", level=2)
    add_para(doc, "关闭自动只停止“自动切换与自动执行”，不会关闭分析大脑。每次扫描仍用同一套冻结总策略计算推荐栏；手动模式只决定实际运行哪个单独策略。这样才能把“系统建议”和“用户实际选择”分开，而不是关掉自动后突然换一套判断逻辑。")
    doc.add_heading("5.4 三层环境错配保护", level=2)
    add_para(doc, "基础状态机先选出策略，保护层再检查“策略与真实赚钱环境是否已经错位”。保护只覆盖自动目标，不改写底层已确认状态；条件消失后仍回到原基础路由，避免为了少数年份重造整套状态机。")
    add_table(doc, ["保护层", "触发条件", "临时动作", "为什么这样做"], [
        ["快速策略过热保护", "基础策略为快速突破；A500近20日≥9%；市场宽度≥65%；小盘相对优势≤-5%；连续2个交易日", "进入存在熊市风险", "指数与多数股票已经大涨、但小盘明显掉队时，快速追涨的盈亏比容易恶化；用两日确认过滤单日噪声。"],
        ["快速策略扩散转弱保护", "基础策略为快速突破；A500近20日≥4%；市场宽度≤50%；小盘相对优势≤-4%", "当日进入存在熊市风险", "指数仍强但上涨面已经收窄时，停止把“指数强”误当成“突破策略仍好做”。该层强调及时性，因此不额外等待。"],
        ["趋势环境错配保护", "基础策略为趋势回调；市场为交易区间；A500近20日≤-2%；市场宽度≤40%；小盘相对优势≥2%", "临时改用小市值反转", "指数偏弱、普涨不足而小盘相对占优时，继续等趋势回调容易反复受伤；改用横截面超跌修复更匹配环境。"],
    ], [1800, 3450, 1650, 2460], font_size=8.2)
    add_callout(doc, "保护层不是新的第六种策略", "它们是总策略的安全覆盖：前两层暂停自动新仓，第三层把趋势回调临时替换为小市值反转。手动模式仍可选择单独策略，但那属于用户主动偏离自动基线。", fill=PALE_BLUE, accent=BLUE)


def add_strategy_detail(doc: Document):
    doc.add_heading("6. 五个子策略详解", level=1)
    add_callout(doc, "共同原则", "五个子策略不是并行持仓篮子。自动模式只允许其中一个成为当前目标策略；单票策略按风险与仓位上限下单，组合策略按目标组合比例下单。", fill=PALE_TEAL, accent=TEAL)

    doc.add_heading("6.1 趋势回调", level=2)
    add_para(doc, "为什么选择：上涨趋势中的有序回落通常比直接追高更容易定义风险。它是震荡默认和风格扩散时的主力策略，因为可覆盖的股票更广，且能用EMA20、回调深度和量能确认过滤弱反弹。")
    add_table(doc, ["环节", "规则"], [
        ["适用环境", "牛市或正常上升趋势；震荡时只放行更高分信号"],
        ["形态", "紧/正常/宽通道或趋势型区间；近4根K线触及EMA20；回调深度约0.35–2.4 ATR"],
        ["质量", "信号棒质量至少65；缩量回踩或放量强实体加分；信号棒不能过长"],
        ["触发", "买入触发价为信号K线高点上方一个最小价位；未突破不追"],
        ["评分门槛", "强牛原始分至少103；震荡至少108"],
        ["保护", "结构保护与约3 ATR硬保护取更紧者；盈利达到1.12R后把保护价抬到成本附近"],
        ["过热拦截", "信号日前5个交易日累计涨幅达到24%时不创建趋势回调买单"],
        ["最大追价", "近5日涨幅20%–24%时最多高于触发价2%；其余趋势信号最多高于触发价3%；超过就撤单，不追着买"],
        ["退出", "当前默认TP1不卖；TP1后14:45跌破MA5则退出，MA5替代固定TP2"],
    ], [1900, 7460], font_size=9.2)

    doc.add_heading("6.2 横盘轮动", level=2)
    add_para(doc, "为什么选择：在非系统熊市、又缺少持续趋势时，追突破容易反复被假突破打脸。横盘轮动改为在40日区间下沿寻找“跌不动并开始收回”的承接。")
    add_table(doc, ["环节", "规则"], [
        ["适用环境", "非系统熊市、非快速上涨；自动路由主要在拥挤风险出现时选择"],
        ["位置", "40日区间下沿，不能深度跌破；区间宽度约3–14 ATR"],
        ["反转", "出现失败跌破收回，或强收盘反转棒；近5日回撤0.8–4.5 ATR"],
        ["成交量", "约为20日均量的1.0–2.2倍，既不能枯竭也不能恐慌爆量"],
        ["涨幅/质量", "反转日涨幅3%–8%，纯价格质量58–94；过热也会被拦截"],
        ["入场", "使用限价低吸，价格回落到计划价才成交"],
        ["退出", "第一目标为区间中线，卖80%；余仓看区间上沿，保护移至保本"],
    ], [1900, 7460], font_size=9.2)

    doc.add_heading("6.3 快速突破", level=2)
    add_para(doc, "为什么选择：快速上涨时，核心强势股突破可能比等待深回调更有效；但它长期优势较薄，因此只在A500与市场宽度共同确认的普涨加速阶段启用。")
    add_table(doc, ["环节", "规则"], [
        ["适用环境", "牛市已确认，A500近20日涨幅至少6%，市场宽度至少50%"],
        ["强势要求", "收盘突破40日高点或突破后有效跟随；5日/20日涨幅至少2%/6%"],
        ["质量", "价格质量至少90；量比1.3–2.6；信号日涨幅4%–8%；距60日高点不超过5%"],
        ["防追高", "相对EMA20延伸不超过3.5 ATR；突破棒弱收盘、上影明显或过长会拦截"],
        ["入场", "下一交易日只有真正越过信号K线高点才触发"],
        ["退出", "第一目标2R卖30%；3个可卖交易日仍未达到0.5R则退出；当前关闭2R动态追踪"],
    ], [1900, 7460], font_size=9.2)

    doc.add_heading("6.4 抱团龙头动量", level=2)
    add_para(doc, "为什么选择：强牛初段经常由高流动性龙头带动。该组合从成交额最活跃的股票中选择20日动量最强者，试图捕捉“资金抱团但尚未过度拥挤”的阶段。")
    add_table(doc, ["环节", "规则"], [
        ["目标池", "当日成交额至少5000万元且20日涨幅>-100%；按成交额取前100只"],
        ["选股", "在前100只中按20日涨幅排序，取前8只"],
        ["仓位", "组合目标总仓位95%，8只等权，单只约11.875%"],
        ["环境", "强牛默认；当crowd过度拥挤信号确认后反而退出该策略"],
        ["退出", "目标池变化、路由变化，或从最高收盘回撤8%等保护条件"],
    ], [1900, 7460], font_size=9.2)

    doc.add_heading("6.5 小市值反转", level=2)
    add_para(doc, "为什么选择：它用于替代旧的区间反转思路，在偏弱震荡中不猜单票箱体，而是利用小市值与短期超跌的横截面排名，押注风格修复。")
    add_table(doc, ["环节", "规则"], [
        ["基础过滤", "价格2–100元；20日平均成交额至少3000万元；近5日下跌；当日涨跌幅绝对值<9.5%"],
        ["选股", "在有效股票中取流通市值最小10%，再取近5日跌幅最大的20只"],
        ["仓位", "组合目标总仓位95%，20只等权，单只约4.75%"],
        ["适用环境", "震荡、A500短线偏弱、小盘优势尚未锁定时；系统熊市或弱势门禁止开仓"],
        ["退出", "离开目标池或路由切换；技术保护价只是数据库兜底，不替代组合换仓"],
    ], [1900, 7460], font_size=9.2)
    add_callout(doc, "实现口径提醒", "研究报告把抱团与小市值组合描述为“周频”。但当前生产代码会在每次全市场扫描时重算目标池，并未固定某个星期几才换仓。因此现状更接近“按扫描频率检查组合”；如果要严格复刻周频回测，还需增加固定再平衡日约束。", fill=PALE_RED, accent=RED)


def add_dashboard_ops(doc: Document):
    doc.add_heading("7. 看板页面与日常操作", level=1)
    add_table(doc, ["页面", "主要用途", "重点看什么"], [
        ["总览", "快速查看账户、净值、持仓、最新扫描与风险状态", "当前策略、A500状态、待触发订单、净值和持仓保护价"],
        ["市场雷达", "全主板扫描和单股临时分析", "候选是否有完整入场/保护/目标计划；扫描日期是否最新"],
        ["模拟交易", "手动委托、自动交易开关、资金与持仓管理", "委托类型、可卖数量、T+1锁定、待成交规则"],
        ["订单与成交", "查看全部委托、成交明细和系统日志", "为何成交、为何撤单、策略切换和风控退出来源"],
        ["绩效分析", "查看模拟账户走势与每笔已实现盈亏", "净值、历史下跌、盈利/亏损分布"],
        ["系统设置", "自动/手动策略、风险、费用、T+1与换仓保护", "自动路线、缓冲计数、严格换仓保护是否开启"],
    ], [1500, 4000, 3860], font_size=9.1)
    doc.add_heading("7.1 推荐的每日流程", level=2)
    add_numbered(doc, [
        "开盘前确认平台已启动，顶部A500日期与当前策略没有停留在旧数据。",
        "查看策略设置页：自动是否开启、当前运行策略、推荐理由和换挡缓冲计数。",
        "检查待成交委托：确认触发方向、数量、资金占用和是否为旧策略遗留买单。",
        "交易时段只观察条件是否真实触发，不手工把未触发策略单改成追价单。",
        "收盘后等待自动扫描，查看市场状态、全市场成功扫描数量和本轮新增挂单。",
        "检查系统日志中的撤单、T+1延后、路由退出和MA5退出信息。",
        "每周按策略拆分复盘胜率、平均盈亏、PF、最大回撤、资金占用和退出原因。",
    ])
    doc.add_heading("7.2 立即扫描按钮实际做什么", level=2)
    add_para(doc, "“立即扫描”不是只刷新候选股票。它会先强制刷新A500状态，再扫描全主板并重算全市场横截面指标，随后更新总策略推荐；自动开启时才执行路线切换和挂单同步。扫描不会跳过确认日数，也不会在闭市时直接成交。")
    doc.add_heading("7.3 启动、端口与远程访问", level=2)
    add_table(doc, ["项目", "当前口径", "说明"], [
        ["启动入口", "启动模拟交易看板.bat", "批处理使用pa-agent环境启动当前项目；修改Python后必须重启后端。"],
        ["监听地址", "127.0.0.1:8669", "127.0.0.1是本机回环地址，端口为8669。"],
        ["本机访问", "http://127.0.0.1:8669", "请在运行看板的电脑上使用该地址。"],
        ["另一台电脑", "另设可信网络的监听地址", "需确认两端已建立组网连接，并且Windows防火墙仅放行可信网络的TCP 8669。"],
        ["开机启动", "由Windows启动任务调用批处理", "启动后仍应检查端口是否监听、顶部数据日期是否更新；开机自启不等于服务一定健康。"],
    ], [1800, 2850, 4710], font_size=8.8)
    add_callout(doc, "远程与本地可以同时使用", "看板是同一个后端服务，多个浏览器可以同时打开；它们共享同一模拟账户、订单和策略状态。不要把两台电脑当成两个独立账户，同时修改设置时以后一次写入为准。", fill=PALE_BLUE, accent=BLUE)


def add_orders(doc: Document):
    doc.add_heading("8. 模拟订单、成交与T+1", level=1)
    doc.add_heading("8.1 普通限价单与价格条件单必须分开理解", level=2)
    add_table(doc, ["委托类型", "买入规则", "卖出规则", "适合用途"], [
        ["普通限价单", "实时价≤买入限价时可成交；限价高于现价属于可立即成交委托", "实时价≥卖出限价时可成交；限价低于现价属于可立即成交委托", "愿意接受不差于该价格的普通买卖"],
        ["上涨触发条件单", "价格涨到或高于触发价才买", "价格涨到或高于触发价才卖", "突破买入、到价止盈"],
        ["下跌触发条件单", "价格跌到或低于触发价才买", "价格跌到或低于触发价才卖", "回落低吸、跌破止损"],
        ["策略STOP单", "后续价格越过策略触发价才买", "主要由风控模块生成", "趋势回调与快速突破"],
    ], [1700, 2680, 2680, 2300], font_size=8.7)
    add_callout(doc, "为什么闭市后不会“立即成交”", "即使普通限价单已经优于现价，系统也只在工作日09:30–11:30和13:00–15:00连续竞价时段撮合。闭市、午休或周末只保留委托，等待下一有效实时价格。", fill=PALE_GOLD, accent=GOLD)
    doc.add_heading("8.2 自动策略订单", level=2)
    add_bullets(doc, [
        "趋势回调和快速突破使用策略STOP买单：扫描日只生成计划，下一交易日越过触发价才成交。",
        "横盘轮动使用限价买单：后续价格回到计划低吸价才成交。",
        "抱团龙头与小市值组合以已收盘价生成限价买单；只有后续交易时段价格不高于该价才成交。",
        "T日收盘生成的自动买入信号，只在T+1交易日盘中等待触发；T+1收盘形成更新日K后仍未成交，系统在下一次全市场扫描时自动撤单。",
        "T+1早盘的强制扫描不会把信号日改成当天，也不会按点击次数增加确认天数；到期判断使用订单保存的signal_bar_time与最新已收盘日K比较。",
        "同一股票已有持仓或已有待买单时，不重复创建新买单。",
    ])
    doc.add_heading("8.3 T+1按数量控制", level=2)
    add_bullets(doc, [
        "当天买入的数量不进入可卖数量；第二个交易日才可卖。",
        "提交卖单时立即校验，不允许先挂一张违法卖单再等撮合时拒绝。",
        "已有待卖单会占用可卖数量；界面把持仓总数、可卖数和可新增卖单数量分开显示。",
        "同一股票混合旧仓和当日新买时，只允许卖出旧仓可卖部分。",
        "自动止损或策略切换若遇到T+1，会记录延后原因，等可卖时再执行；这意味着跳空风险无法被代码消除。",
    ])
    doc.add_heading("8.4 模拟费用", level=2)
    add_table(doc, ["项目", "当前值", "怎样计入"], [
        ["佣金", "0.025%，最低5元", "买卖双向计入"],
        ["印花税", "卖出0.05%", "仅卖出计入"],
        ["滑点", "5 bp", "买入价格上调、卖出价格下调"],
        ["交易单位", "100股整数倍", "不足100股不创建自动买单"],
    ], [2200, 2100, 5060], font_size=9.5)


def add_risk(doc: Document):
    doc.add_heading("9. 仓位、换仓与风险控制", level=1)
    doc.add_heading("9.1 当前默认仓位参数", level=2)
    add_table(doc, ["参数", "冻结/当前值", "作用"], [
        ["初始模拟资金", "100万元", "账户数据库初始化口径，不等于回测资金"],
        ["单笔风险", "账户净值的1%", "单票策略按入场价与保护价距离计算数量"],
        ["单票仓位上限", "15%", "防止单一股票占用过多资金"],
        ["最大同时持仓", "18只", "含持仓与待买股票；对应当前稳定生产基线"],
        ["抱团组合", "95% / 8只等权", "每只目标约11.875%"],
        ["小市值组合", "95% / 20只等权", "每只目标约4.75%"],
    ], [2200, 2400, 4760], font_size=9.2)
    doc.add_heading("9.2 手动切换与自动切换", level=2)
    add_table(doc, ["场景", "撤什么", "旧仓怎么处理", "新策略何时买"], [
        ["手动切换", "只撤旧策略未成交买单", "已有持仓和卖出保护全部保留", "重新扫描后可按手动策略创建新单"],
        ["自动切换 + 严格保护开启", "撤旧策略未成交买单", "给旧自动仓安排退出；手动仓不动", "旧自动仓清完后才买"],
        ["自动切换 + 严格保护关闭", "撤旧策略未成交买单", "旧自动仓挂卖；手动仓不动", "用扣除旧仓和待买单后的动态剩余预算同步挂买"],
        ["进入熊市风险", "撤销不应继续的自动买单", "按严格路线退出旧自动仓", "不创建新买单"],
    ], [2000, 2250, 2850, 2260], font_size=8.6)
    add_callout(doc, "为什么默认开启严格换仓保护", "当前+440.40%的完整期回测口径是假设旧自动仓退出后才允许新策略买入。关闭后是“受控边退边换”，操作更灵活，但已经偏离验证口径，不能继续拿同一个历史结果为它背书。", fill=PALE_GOLD, accent=GOLD)
    doc.add_heading("9.3 保护顺序", level=2)
    add_numbered(doc, [
        "T+1先决定今天能不能卖。不能卖时，任何保护都只能登记等待。",
        "硬保护与策略结构保护取更紧的一条，保护线只能收紧，不能因市场变差而放宽。",
        "达到盈利条件后按策略抬保护价或部分止盈。",
        "趋势策略TP1后由14:45的MA5规则接管剩余仓位。",
        "策略路由变化会给旧自动仓安排退出，但不清理用户手动仓。",
    ])


def add_backtest(doc: Document):
    doc.add_heading("10. 回测证据与参数治理", level=1)
    add_para(doc, "当前生产基线采用18只持仓、三层环境错配保护，以及趋势回调的1.12R保本、过热拦截和分层追价限制。选择仍遵循“累计收益 > 胜率 > 回撤 > PF > 其他”，但必须同时通过重点期与留出期检验，不能只盯完整期最高点。")
    doc.add_heading("10.1 完整期版本对比", level=2)
    add_table(doc, ["版本（2018-01-02至2026-08-07）", "累计收益", "胜率", "最大回撤", "PF"], [
        ["加入环境保护前", "+401.45%", "56.14%", "9.92%", "2.205"],
        ["两层通用保护", "+424.26%", "56.58%", "9.94%", "2.206"],
        ["当前三层保护＋交易细节优化", "+440.40%", "56.86%", "9.94%", "2.255"],
    ], [3440, 1600, 1400, 1600, 1320], font_size=9.0)
    add_callout(doc, "改动带来的不是单纯追收益", "相对两层保护基线，当前版完整期收益提高约16.13个百分点，胜率提高约0.28个百分点，最大回撤基本持平，PF由2.206提高到2.255。也就是说，收益改善没有靠明显放大历史回撤换来。", fill=PALE_TEAL, accent=TEAL)

    doc.add_heading("10.2 重点期与留出期", level=2)
    add_table(doc, ["验证口径", "版本", "收益", "胜率/负月", "最大回撤", "PF"], [
        ["2024-10-10至2026-08-07连续运行", "两层保护", "+106.69%", "50.29%；负月9/23", "9.94%", "2.217"],
        ["2024-10-10至2026-08-07连续运行", "当前版", "+111.74%", "51.16%；负月7/23", "9.94%", "2.294"],
        ["2024-10-10从现金起步", "当前版", "+108.54%", "51.29%", "9.61%", "2.308"],
        ["2025-10-01至2026-08-07留出期", "当前版", "+40.34%", "负月4/11", "6.66%", "—"],
    ], [2480, 1450, 1250, 1700, 1250, 1230], font_size=8.5)
    add_bullets(doc, [
        "重点连续区间的负收益月份由9个降到7个，最长连续负月由4个月降到3个月。",
        "留出期相对两层保护基线：收益由+40.00%提高到+40.34%，最大回撤由6.69%降到6.66%，负月由5/11降到4/11。",
        "快速扩散转弱保护只触发4个交易日（2020年2日、2025年2日），说明它不是长期关掉快速策略，而是在少数错配点暂停。",
        "分层追价的1.65%–2.50%邻域结果一致，因此生产参数取更容易理解的2%。",
    ])

    doc.add_heading("10.3 当前版逐年收益", level=2)
    yearly = [
        ["2018", "+25.27%"], ["2019", "+4.10%"], ["2020", "+41.03%"],
        ["2021", "+35.95%"], ["2022", "-0.05%"], ["2023", "-1.40%"],
        ["2024", "+4.92%"], ["2025", "+70.72%"], ["2026（至08-07）", "+22.44%"],
    ]
    add_table(doc, ["年份", "区间收益"], yearly, [3000, 6360], font_size=9.2)
    add_callout(doc, "2022与2023仍未做到年年盈利", "当前版2022约-0.05%、2023约-1.40%。系统目标是减少环境错配并改善长期复利，不是用针对单一年份的补丁把所有负数抹掉。2013–2017只作为旧市场压力测试，特别是2015杠杆危机和2016熔断，不作为最近市场的主要调参目标。", fill=PALE_RED, accent=RED)

    doc.add_heading("10.4 如何避免继续过拟合", level=2)
    add_bullets(doc, [
        "明确数据截止日为2026-08-07；之后出现的行情只能作为新的前向样本，不能悄悄写回旧结果。",
        "任何新参数先作为独立变体，分别报告完整期、2024-10-10重点期、2025-10留出期、旧市场压力样本和参数邻域稳定性。",
        "不能只删掉亏损交易；必须重走候选、排序、资金占用、T+1、费用和成交路径。",
        "关闭严格换仓保护、改变18只上限或改变组合再平衡频率后，应视为新策略版本，当前+440.40%不再直接适用。",
        "旧市场样本用于暴露脆弱点，最近市场用于主要评价；两者权重不同，但都不能被藏起来。",
    ])


def add_limits(doc: Document):
    doc.add_heading("11. 已知限制、故障排查与维护", level=1)
    doc.add_heading("11.1 已知限制", level=2)
    add_table(doc, ["限制", "可能造成什么偏差", "正确处理"], [
        ["现存主板股票池", "早期退市/ST股票缺失，历史结果可能被高估", "不把回测当可复制承诺；后续维护历史成分股数据"],
        ["当前市值快照回推", "历史横截面市值排名不是严格时点数据", "把短期回放视为代理，不宣称完全复刻"],
        ["A500代理", "极致抱团、微盘或深度价值行情可能失真", "同时观察微观集中度和大小盘信号"],
        ["Level-1快照", "无法模拟排队、封单和真实冲击成本", "只用于模拟触发与估值；实盘前重做执行审计"],
        ["涨跌停与T+1", "保护价触发也可能卖不出", "接受跳空/流动性风险，不能把止损理解为保证成交"],
        ["组合再平衡频率", "代码按扫描重算，可能偏离报告的严格周频", "若要复刻周频，增加固定再平衡日并重新回测"],
        ["扫描耗时与数据失败", "部分股票缺数会减少样本或导致路由数据不足", "看成功扫描数；少于300个有效样本时路由保持风险状态"],
    ], [1900, 3650, 3810], font_size=8.7)
    doc.add_heading("11.2 常见问题", level=2)
    add_table(doc, ["现象", "最可能原因", "处理方法"], [
        ["扫描多次，1/3没有增加", "同一数据日不会重复计数", "等待下一已收盘交易日；这是正确行为"],
        ["重启后计数看似变化", "平台回放最近20日重建路由历史", "以“判断数据日”为准，不以启动次数为准"],
        ["关掉自动后推荐仍是原策略", "推荐大脑始终运行，自动开关只控制执行", "如需改变实际策略，在手动模式选择卡片"],
        ["闭市时限价已满足但不成交", "只在连续竞价时段撮合", "等待下一个交易时段和有效实时快照"],
        ["当天买入不能挂卖单", "A股T+1提交校验", "第二个交易日再卖；混合仓只卖旧仓可卖部分"],
        ["卖出按钮显示“已有卖单”", "可卖数量已被待卖单占用", "先检查或撤销原卖单"],
        ["自动切换后没有新买单", "严格换仓保护开启，旧自动仓未清完", "等待退出；或明确接受偏离回测后关闭严格保护"],
        ["修改Python后界面仍旧", "后端进程未重启", "重启看板；纯前端改动可先Ctrl+F5"],
    ], [2200, 3200, 3960], font_size=8.8)
    doc.add_heading("11.3 数据与备份", level=2)
    add_bullets(doc, [
        "模拟账户核心文件为 data/paper_trading.db；它包含资金、持仓、订单、成交、设置和路由状态，不是可随意删除的缓存。",
        "reports/market_top_latest.json 与 .md 是最近一次扫描结果，可重建，不等同于账户数据库。",
        "修改策略前先备份数据库、config.json和当前说明书；不要用删除缓存的方式处理账户异常。",
        "重置模拟账户会清空持仓、订单、成交和净值历史，应只在明确确认后操作。",
    ])
    doc.add_heading("11.4 Git版本备份", level=2)
    add_bullets(doc, [
        "项目已建立Git仓库，远程地址见项目配置。",
        "提交前先查看git status，确认没有把data/paper_trading.db、行情缓存、临时报告或密钥误加入版本控制。",
        "远程与本地出现unrelated histories时，不要直接强推覆盖；先明确保留哪一侧历史，再做合并或建立干净分支。",
        "Word说明书属于交付文档；策略代码或回测口径改变后，应同步更新生成器与最终docx，再一起提交。",
    ])


def read_current_snapshot() -> dict:
    result = {
        "active": "未知",
        "route": "未知",
        "reason": "无",
        "evaluation_date": "无",
        "metrics": {},
        "settings": {},
    }
    if not DB_PATH.exists():
        return result
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    try:
        settings = conn.execute("SELECT * FROM settings WHERE id=1").fetchone()
        if settings:
            result["settings"] = dict(settings)
        rows = conn.execute(
            "SELECT key,value FROM metadata WHERE key IN ('active_strategy_key','strict_router_state')"
        ).fetchall()
        meta = {str(row["key"]): str(row["value"]) for row in rows}
        result["active"] = meta.get("active_strategy_key", "未知")
        state = json.loads(meta.get("strict_router_state", "{}"))
        latest = state.get("last_result") or {}
        result["route"] = latest.get("route", state.get("current_route", "未知"))
        result["reason"] = latest.get("reason", state.get("last_reason", "无"))
        result["evaluation_date"] = latest.get("evaluation_date", "无")
        result["metrics"] = latest.get("metrics") or {}
    except Exception:
        pass
    finally:
        conn.close()
    return result


def route_label(key: str) -> str:
    return {
        "strict_single_cash_gate_405": "自动总策略",
        "trend_pullback": "趋势回调",
        "range_rotation_sentiment": "横盘轮动",
        "leader_breakout_sentiment": "快速突破",
        "crowding_momentum": "抱团龙头动量",
        "small_cap_reversal": "小市值反转",
        "cash": "存在熊市风险",
    }.get(key, key)


def add_appendix(doc: Document, snapshot: dict):
    doc.add_heading("12. 附录：冻结参数、当前快照与代码依据", level=1)
    doc.add_heading("12.1 自动路由冻结参数", level=2)
    add_table(doc, ["参数", "值", "说明"], [
        ["最大持仓", "18只", "当前稳定生产基线"],
        ["普通策略换挡", "3个交易日", "目标策略变化后的缓冲"],
        ["牛市确认", "3个交易日", "A500牛市原始条件"],
        ["抱团风险确认", "2个交易日", "识别过度拥挤"],
        ["小盘优势确认", "3个交易日", "过滤单日脉冲"],
        ["快速加速", "A500 20日≥6%，宽度≥50%", "只在普涨强市启用快速突破"],
        ["弱势风险门", "A500/MA250≤-2%，20日≤8%，连续5日", "慢熊前提前停手"],
        ["快速过热保护", "20日≥9%，宽度≥65%，小盘优势≤-5%，连续2日", "快速突破环境过热且风格分化时暂停自动新仓"],
        ["快速扩散转弱", "20日≥4%，宽度≤50%，小盘优势≤-4%", "指数强但赚钱面收窄时当日暂停快速突破"],
        ["趋势环境错配", "交易区间；20日≤-2%，宽度≤40%，小盘优势≥2%", "临时从趋势回调切到小市值反转"],
        ["趋势保本", "1.12R", "达到后把保护价抬到成本附近"],
        ["趋势过热禁买", "近5日涨幅≥24%", "不继续追已经明显过热的趋势信号"],
        ["趋势最大追价", "20%–24%涨幅：2%；其余：3%", "实时价格超过触发价上限时撤单"],
        ["风险门宽度阈值", "≤100%", "冻结代码中基本不构成额外过滤，实际主要由MA250偏离和20日涨幅决定"],
    ], [2500, 3000, 3860], font_size=9.0)
    doc.add_heading("12.2 编制时模拟账户快照", level=2)
    m = snapshot.get("metrics") or {}
    snapshot_rows = [
        ["数据截止日", str(snapshot.get("evaluation_date") or "无")],
        ["运行模式", route_label(str(snapshot.get("active") or "未知"))],
        ["自动目标策略", route_label(str(snapshot.get("route") or "未知"))],
        ["路由理由", str(snapshot.get("reason") or "无")],
        ["A500收盘", str(m.get("a500_close", "无"))],
        ["A500相对MA250", f"{m.get('a500_ma250_gap_pct', '无')}%"],
        ["A500近20日", f"{m.get('a500_return20_pct', '无')}%"],
        ["市场宽度", f"{float(m.get('breadth_above_ma20', 0))*100:.2f}%" if m.get("breadth_above_ma20") is not None else "无"],
        ["有效样本", str(m.get("sample_size", "无"))],
    ]
    add_table(doc, ["项目", "编制时读取值"], snapshot_rows, [3000, 6360], font_size=9.5)
    add_callout(doc, "快照不是永久结论", "本节只是证明说明书编制时读取了真实数据库状态。市场状态会随下一已收盘交易日变化，日常判断应以看板最新“判断数据日”为准。", fill=PALE_BLUE, accent=BLUE)
    doc.add_heading("12.3 主要代码与文档依据", level=2)
    add_table(doc, ["文件", "本说明书核对内容"], [
        ["pa_rule_engine/portfolio_router.py", "五策略路由、横截面指标、确认计数、弱势门、组合选股"],
        ["pa_rule_engine/strategy_router.py", "策略说明、公开三态、A500环境和推荐逻辑"],
        ["pa_rule_engine/market_regime.py", "慢熊、隐藏过渡、脆弱恢复与新仓政策"],
        ["pa_rule_engine/rules.py", "趋势回调、横盘轮动、快速突破的入场与交易计划"],
        ["pa_rule_engine/paper_broker.py", "仓位计算、订单类型、费用、T+1、止盈止损和换仓退出"],
        ["pa_rule_engine/dashboard.py", "自动/手动切换、扫描流程、定时任务、页面状态和路线执行"],
        ["pa_rule_engine/realtime.py", "连续竞价撮合时段"],
        ["config.json", "当前默认扫描、风险、费用、评分与市场参数"],
        ["reports/final_recent_priority_validation.json", "+440.40%当前生产基线、重点期、留出期与逐年结果"],
        ["reports/recent_priority_optimization_conclusion.md", "三层保护、趋势交易细节优化、参数邻域与应用结论"],
        ["reports/2013_2015_2017_loss_attribution_and_general_repair.md", "旧市场压力测试及两层通用保护的来源"],
        ["data/paper_trading.db", "当前运行模式、路由快照和实际设置"],
    ], [3900, 5460], font_size=8.9)
    doc.add_heading("12.4 版本治理建议", level=2)
    add_para(doc, "下列任何一项改变，都应把版本号升级并重新验证：路由优先级、确认天数、最大持仓、弱势门阈值、严格换仓保护默认值、组合再平衡频率、费用、滑点、T+1、评分门槛、出场规则或历史股票池。说明书也要同步更新，别让代码偷偷长大、文档还停在童年——那种系统最会在关键时刻装无辜。")


def set_core_properties(doc: Document):
    props = doc.core_properties
    props.title = "PA量化平台完整说明书"
    props.subject = "严格单策略切换、五个子策略、模拟订单与风险控制"
    props.author = "PA Rule Pilot"
    props.keywords = "A股, 量化, 模拟交易, 策略路由, 风险控制"
    props.comments = "基于2026-08-13当前生产代码、数据库状态和截至2026-08-07的回测数据编制"


def build():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    draw_state_machine(FIGURE_PATH)
    snapshot = read_current_snapshot()
    doc = Document()
    style_document(doc)
    set_core_properties(doc)
    add_title_page(doc)
    add_contents(doc)
    add_platform_overview(doc)
    add_workflow(doc)
    add_rationale(doc)
    add_market_state(doc)
    add_routing(doc)
    add_strategy_detail(doc)
    add_dashboard_ops(doc)
    add_orders(doc)
    add_risk(doc)
    add_backtest(doc)
    add_limits(doc)
    add_appendix(doc, snapshot)
    add_header_footer(doc)
    doc.save(OUT_PATH)
    print(OUT_PATH)


if __name__ == "__main__":
    build()
