from __future__ import annotations

from pathlib import Path

from docx import Document
from docx.enum.table import WD_CELL_VERTICAL_ALIGNMENT, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Pt, RGBColor


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "docs" / "PA量化平台完整说明书_2026-08-14_更新版.docx"
OUTPUT = ROOT / "docs" / "PA量化平台完整说明书_2026-08-20_更新版.docx"

FONT = "Microsoft YaHei"
FONT_EN = "Arial"
INK = "243746"
NAVY = "17324D"
BLUE = "286A8E"
TEAL = "0F8B8D"
WHITE = "FFFFFF"
LIGHT = "F5F7F9"
TABLE_INDENT_DXA = 120


def set_run_font(run, *, size: float = 11, color: str = INK, bold: bool | None = None):
    run.font.name = FONT
    rpr = run._element.get_or_add_rPr()
    rpr.rFonts.set(qn("w:ascii"), FONT_EN)
    rpr.rFonts.set(qn("w:hAnsi"), FONT_EN)
    rpr.rFonts.set(qn("w:eastAsia"), FONT)
    run.font.size = Pt(size)
    run.font.color.rgb = RGBColor.from_string(color)
    if bold is not None:
        run.bold = bold


def all_paragraphs(doc: Document):
    for paragraph in doc.paragraphs:
        yield paragraph
    for table in doc.tables:
        for row in table.rows:
            for cell in row.cells:
                yield from cell.paragraphs
    for section in doc.sections:
        yield from section.header.paragraphs
        yield from section.footer.paragraphs
        for table in section.header.tables:
            for row in table.rows:
                for cell in row.cells:
                    yield from cell.paragraphs


def replace_text(doc: Document, old: str, new: str, *, required: bool = True):
    count = 0
    for paragraph in all_paragraphs(doc):
        if old not in paragraph.text:
            continue
        full = paragraph.text.replace(old, new)
        if paragraph.runs:
            paragraph.runs[0].text = full
            for run in paragraph.runs[1:]:
                run.text = ""
        else:
            set_run_font(paragraph.add_run(full))
        count += 1
    if required and not count:
        raise RuntimeError(f"没有找到待替换文本：{old}")
    return count


def find_paragraph(doc: Document, exact: str):
    for paragraph in doc.paragraphs:
        if paragraph.text.strip() == exact:
            return paragraph
    raise RuntimeError(f"没有找到段落：{exact}")


def find_table(doc: Document, first_header: str):
    for table in doc.tables:
        if table.rows and table.rows[0].cells and table.rows[0].cells[0].text.strip() == first_header:
            return table
    raise RuntimeError(f"没有找到表格：{first_header}")


def find_table_headers(doc: Document, headers: list[str]):
    for table in doc.tables:
        actual = [cell.text.strip() for cell in table.rows[0].cells]
        if actual == headers:
            return table
    raise RuntimeError(f"没有找到表格表头：{headers}")


def set_cell_text(cell, text: str, *, size: float = 9.0, color: str = INK, bold: bool = False,
                  align=WD_ALIGN_PARAGRAPH.LEFT):
    paragraph = cell.paragraphs[0]
    paragraph.alignment = align
    paragraph.paragraph_format.space_after = Pt(0)
    for run in paragraph.runs:
        run.text = ""
    set_run_font(paragraph.add_run(str(text)), size=size, color=color, bold=bold)


def set_cell_shading(cell, color: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = tc_pr.find(qn("w:shd"))
    if shd is None:
        shd = OxmlElement("w:shd")
        tc_pr.append(shd)
    shd.set(qn("w:fill"), color)


def set_cell_margins(cell, *, top=80, bottom=80, start=120, end=120):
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


def prevent_row_split(row):
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:cantSplit")) is None:
        tr_pr.append(OxmlElement("w:cantSplit"))


def repeat_header(row):
    tr_pr = row._tr.get_or_add_trPr()
    if tr_pr.find(qn("w:tblHeader")) is None:
        marker = OxmlElement("w:tblHeader")
        marker.set(qn("w:val"), "true")
        tr_pr.append(marker)


def set_table_geometry(table, widths_dxa: list[int]):
    total = sum(widths_dxa)
    table.autofit = False
    table.alignment = WD_TABLE_ALIGNMENT.LEFT
    tbl_pr = table._tbl.tblPr
    for tag_name, attrs in (
        ("w:tblW", {"w:w": str(total), "w:type": "dxa"}),
        ("w:tblInd", {"w:w": str(TABLE_INDENT_DXA), "w:type": "dxa"}),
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
        for index, cell in enumerate(row.cells):
            width = widths_dxa[min(index, len(widths_dxa) - 1)]
            tc_pr = cell._tc.get_or_add_tcPr()
            tc_w = tc_pr.find(qn("w:tcW"))
            if tc_w is None:
                tc_w = OxmlElement("w:tcW")
                tc_pr.append(tc_w)
            tc_w.set(qn("w:w"), str(width))
            tc_w.set(qn("w:type"), "dxa")
            cell.vertical_alignment = WD_CELL_VERTICAL_ALIGNMENT.CENTER
            set_cell_margins(cell)


def set_table_borders(table, *, color="D5DCE3", size="4"):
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


def insert_paragraph_before(target, text: str, *, style: str | None = None,
                            size: float = 11, color: str = INK, bold: bool = False):
    paragraph = target.insert_paragraph_before(style=style)
    set_run_font(paragraph.add_run(text), size=size, color=color, bold=bold)
    return paragraph


def insert_bullets_before(target, items: list[str]):
    for item in items:
        insert_paragraph_before(target, item, style="List Bullet")


def insert_table_before(doc: Document, target, headers: list[str], rows: list[list[str]],
                        widths_dxa: list[int], *, font_size: float = 8.7):
    table = doc.add_table(rows=1, cols=len(headers))
    set_table_geometry(table, widths_dxa)
    set_table_borders(table)
    repeat_header(table.rows[0])
    for index, header in enumerate(headers):
        set_cell_shading(table.cell(0, index), NAVY)
        set_cell_text(
            table.cell(0, index), header, size=9.0, color=WHITE, bold=True,
            align=WD_ALIGN_PARAGRAPH.CENTER,
        )
    for row_index, values in enumerate(rows):
        cells = table.add_row().cells
        prevent_row_split(table.rows[-1])
        for index, value in enumerate(values):
            if row_index % 2 == 1:
                set_cell_shading(cells[index], LIGHT)
            set_cell_text(
                cells[index], value, size=font_size,
                align=WD_ALIGN_PARAGRAPH.LEFT if index == 0 else WD_ALIGN_PARAGRAPH.CENTER,
            )
    set_table_geometry(table, widths_dxa)
    target._p.addprevious(table._tbl)
    return table


def append_table_row(table, values: list[str], *, font_size: float = 8.7):
    cells = table.add_row().cells
    prevent_row_split(table.rows[-1])
    if len(table.rows) % 2 == 1:
        for cell in cells:
            set_cell_shading(cell, LIGHT)
    for index, value in enumerate(values):
        set_cell_text(
            cells[index], value, size=font_size,
            align=WD_ALIGN_PARAGRAPH.LEFT if index == 0 else WD_ALIGN_PARAGRAPH.CENTER,
        )


def update_snapshot_table(doc: Document):
    table = find_table_headers(doc, ["项目", "编制时读取值"])
    wanted = {
        "数据截止日": "2026-08-20",
        "运行模式": "自动总策略",
        "自动目标策略": "趋势回调",
        "路由理由": "震荡/small信号：趋势回调",
        "A500收盘": "5694.08",
        "A500相对MA250": "-0.634%",
        "A500近20日": "-2.072%",
        "市场宽度": "56.11%",
        "有效样本": "3042",
        "策略版本": "strict_single_cash_gate_405+dual_guard+fast_fade+new_board_q25_main30_delta0+activity_peer_sizing_175_160_200_bull110",
        "创业板 / 科创板权限": "关闭 / 关闭（编制时实时设置）",
        "最近三板完整扫描": "权限改变会令旧结果过期并自动重扫；以看板最新成功数为准",
        "严格换仓 / T+1": "开启 / 开启",
    }
    for row in table.rows[1:]:
        label = row.cells[0].text.strip()
        if label in wanted:
            set_cell_text(row.cells[1], wanted[label], size=8.8)
    append_table_row(table, ["单票上限 / 最大持仓", "20% / 18只"], font_size=8.8)


def build():
    if not SOURCE.exists():
        raise FileNotFoundError(SOURCE)
    doc = Document(SOURCE)

    # 封面、摘要和旧口径的原位更新。
    replace_text(doc, "版本 2.2  ·  2026-08-14", "版本 2.3  ·  2026-08-20")
    replace_text(
        doc,
        "基于当前代码、配置、模拟账户数据库、三板优化研究及最新压力测试编制",
        "基于当前代码、配置、模拟账户数据库、活跃度仓位优化、三板研究及最新压力测试编制",
    )
    replace_text(
        doc,
        "自动总策略：严格单策略切换 + 弱势风险门；子策略包括抱团龙头动量、小市值反转、趋势回调、横盘轮动和快速突破。任意时点只允许一个自动目标策略；风险过高时显示“存在熊市风险”。",
        "自动总策略：严格单策略切换 + 弱势风险门；五个子策略与换挡规则不变。新生产版只在已有合格信号上调整仓位：普通信号、持续活跃信号和同群共振信号分层分配；风险过高时仍显示“存在熊市风险”。",
    )
    replace_text(
        doc,
        "单票仓位上限 / 15% / 防止单一股票占用过多资金",
        "单票仓位上限 / 20% / 最终硬上限；实际数量仍受1%风险、总预算、18只上限和可用资金共同约束",
        required=False,
    )
    replace_text(doc, "单票仓位上限", "单票仓位上限", required=False)
    replace_text(
        doc,
        "由通用1%风险、15%仓位上限再乘25%得到",
        "由通用1%风险、20%仓位上限再乘25%得到",
    )
    replace_text(doc, "单票仓位约≤3.75%", "单票仓位约≤5.00%")
    replace_text(
        doc,
        "当前+440.40%的完整期回测口径是假设旧自动仓退出后才允许新策略买入。",
        "当前+580.13%的主板完整期回测口径是假设严格换仓保护开启，旧自动仓退出后才允许新策略买入。",
    )
    replace_text(
        doc,
        "关闭严格换仓保护、改变18只上限或改变组合再平衡频率后，应视为新策略版本，当前+440.40%不再直接适用。",
        "关闭严格换仓保护、改变18只上限、20%单票上限或改变组合再平衡频率后，应视为新策略版本，当前+580.13%不再直接适用。",
    )
    replace_text(
        doc,
        "当前生产基线采用18只持仓、三层环境错配保护，以及趋势回调的1.12R保本、过热拦截和分层追价限制。",
        "当前生产基线采用18只持仓、20%单票硬上限、三层环境错配保护，以及趋势回调的1.12R保本、过热拦截和分层追价限制；2026-08-20起增加活跃度与同群共振仓位层，但不改变五策略路由。",
    )
    replace_text(
        doc,
        "为什么会同时看到+440.40%、+456.09%和+461.45%",
        "为什么会同时看到+440.40%、+456.09%、+461.45%和+580.13%",
    )
    replace_text(
        doc,
        "三者验证层级不同，不能互相冒充。面板运行逻辑以版本标识和当前设置为准，不因为研究报告数字更高就自动换参数。",
        "前三者属于旧生产与三板研究口径；+580.13%是2026-08-20接入的主板活跃度分层仓位版本。各数字验证层级不同，不能互相冒充；面板运行逻辑以版本标识和当前设置为准。",
    )

    # 第10章前半部分保留2026-08-14的对照实验，但不能再称作“当前版”。
    replace_text(doc, "10.3 当前版逐年收益", "10.3 2026-08-14基线逐年收益（历史衔接）")
    replace_text(
        doc,
        "相对两层保护基线，当前版完整期收益提高约16.13个百分点",
        "相对两层保护基线，2026-08-14基线完整期收益提高约16.13个百分点",
    )
    replace_text(
        doc,
        "当前版2022约-0.05%、2023约-1.40%",
        "该基线2022约-0.05%、2023约-1.40%",
    )
    historical_summary = find_table_headers(doc, ["版本（2018-01-02至2026-08-07）", "累计收益", "胜率", "最大回撤", "PF"])
    for row in historical_summary.rows[1:]:
        if row.cells[0].text.strip() == "当前三层保护＋交易细节优化":
            set_cell_text(row.cells[0], "2026-08-14基线", size=8.8)
    historical_windows = find_table_headers(doc, ["验证口径", "版本", "收益", "胜率/负月", "最大回撤", "PF"])
    for row in historical_windows.rows[1:]:
        if row.cells[1].text.strip() == "当前版":
            set_cell_text(row.cells[1], "2026-08-14基线", size=8.4, align=WD_ALIGN_PARAGRAPH.CENTER)

    # 直接修正仓位表中的当前值。
    risk_table = find_table_headers(doc, ["参数", "冻结/当前值", "作用"])
    for row in risk_table.rows[1:]:
        label = row.cells[0].text.strip()
        if label == "初始模拟资金":
            set_cell_text(row.cells[1], "现存账户100万元；重置默认50万元", size=8.8, align=WD_ALIGN_PARAGRAPH.CENTER)
            set_cell_text(row.cells[2], "账户余额不因回测资金口径自动改写", size=8.8)
        elif label == "单票仓位上限":
            set_cell_text(row.cells[1], "20%", size=9.0, align=WD_ALIGN_PARAGRAPH.CENTER)
            set_cell_text(row.cells[2], "最终硬上限；仍受风险预算、可用资金与18只上限约束", size=8.8)

    # 设计理由中补充为何不用热门硬门、为何暂不采用正式行业门。
    rationale = find_table(doc, "设计问题")
    append_table_row(
        rationale,
        ["为什么不用热门票硬门", "活跃度只调仓位，不推翻技术排序", "统一硬过滤会明显砍掉收益和PF；普通但形态合格的股票仍然保留。"],
        font_size=8.5,
    )
    append_table_row(
        rationale,
        ["为什么暂不用正式行业门", "保留T-1同群共振代理", "正式行业测试完整、留出和重点期收益均较低，历史行业标签还存在最长859天滞后。"],
        font_size=8.5,
    )

    # 第6章：新增仓位覆盖层说明；它不是第六个策略。
    heading7 = find_paragraph(doc, "7. 看板页面与日常操作")
    insert_paragraph_before(heading7, "6.6 活跃度与同群共振仓位层（不是第六策略）", style="Heading 2", size=13, color=BLUE, bold=True)
    insert_paragraph_before(
        heading7,
        "这一层不负责决定市场状态，也不产生独立买点。它只在趋势回调、横盘轮动、快速突破和抱团龙头动量已经给出合格信号后，调整该笔订单能使用的预算；小市值反转完全保持原组合仓位规则。",
    )
    insert_table_before(
        doc,
        heading7,
        ["层级", "判断条件", "原始下单份额调整"],
        [
            ["普通技术信号", "未满足持续活跃，原技术评分与排序合格", "×1.75"],
            ["活跃但孤立", "252日涨停≥6次且近22日≥1次，但同群未确认", "×1.60"],
            ["活跃且同群共振", "活跃条件成立；相关同群20日收益中位数≥0%，站上MA20比例≥70%", "×2.00"],
            ["强牛附加", "强牛状态成立且该策略当日存在买入信号", "再×1.10；总乘数≤2.20"],
        ],
        [1900, 5100, 2360],
        font_size=8.8,
    )
    insert_bullets_before(
        heading7,
        [
            "同群不是今天的官方行业名单：系统从信号日前60个交易日的共同涨跌关系中选取最接近的30只股票，相关系数至少0.25，且至少需要10只有效同群样本。",
            "所有活跃度和同群特征只读取信号日及更早的已收盘日K；订单仍等待后续交易日触发，不因增加仓位层而允许当日抢跑。",
            "历史回测没有真实同花顺热度榜，因此生产推荐版不使用自造热度排名。涨停次数来自日K近似识别，也不等于交易所逐日真实涨停价表。",
            "×1.60低于普通信号×1.75是刻意的：股票虽然活跃但只有孤立脉冲时，系统反而少给一点预算，避免把“热”误当成“可靠”。",
        ],
    )

    # 第7章：补充净值曲线和订单审计字段。
    heading8 = find_paragraph(doc, "8. 模拟订单、成交与T+1")
    insert_paragraph_before(heading8, "7.5 净值曲线与活跃度审计", style="Heading 2", size=13, color=BLUE, bold=True)
    insert_bullets_before(
        heading8,
        [
            "常规定时净值点只在09:30–11:30、13:00–15:00连续竞价期间记录，并按每分钟最后一个点保留；休市轮询不再制造锯齿和跨夜斜线。",
            "总览与绩效页都支持30分钟、1小时、今日和全部范围；拖动滑块可回看历史窗口，悬停可查看时间、净值和相对初始资金变化。",
            "成交、重置账户等真实账户事件仍会写入必要净值点；这与休市期间无意义重复采样不是一回事。",
            "新自动订单保存仓位乘数、活跃标签、年度/近期涨停次数、同群确认、同群数量、同群20日收益中位数、上涨宽度和强牛附加标记，便于事后解释为什么这笔单更大或更小。",
            "已有挂单不会因版本升级被静默改量；新规则只作用于升级后扫描创建的订单。",
        ],
    )

    # 第9章：解释乘数与硬上限的关系。
    heading10 = find_paragraph(doc, "10. 回测证据与参数治理")
    insert_paragraph_before(heading10, "9.4 分层仓位怎样落到真实订单", style="Heading 2", size=13, color=BLUE, bold=True)
    insert_bullets_before(
        heading10,
        [
            "先由原策略按入场价与保护价距离、1%单笔风险计算基础数量，再乘活跃度仓位系数；最后重新经过100股取整、可用资金、已有挂单、18只上限和20%单票硬上限。",
            "乘数不是杠杆。账户没有足够现金、严格换仓保护尚未释放预算或单票已经接近20%时，计划数量会被压缩或拒绝。",
            "创业板/科创板趋势单仍先受新板25%尺度限制，因此按20%单票硬上限计算的理论上限约为5%；它们不能因为普通信号×1.75而绕过新板风险门。",
            "小市值反转是组合排名策略，继续按原20只等权和95%组合预算运行，不使用这套活跃度乘数。",
        ],
    )

    # 第10章：最新生产版本、压力与正式行业测试。
    heading11 = find_paragraph(doc, "11. 已知限制、故障排查与维护")
    insert_paragraph_before(heading11, "10.8 2026-08-20活跃度分层仓位生产版本", style="Heading 2", size=13, color=BLUE, bold=True)
    insert_paragraph_before(
        heading11,
        "本轮目标是提高低平均仓位造成的收益上限，但不填补弱势门主动留出的空仓。选择顺序仍是“收益率＞胜率＞回撤＞PF＞其他”：只在已有高质量信号上增加资金利用率，同时用同群共振限制孤立热门脉冲。",
    )
    insert_table_before(
        doc,
        heading11,
        ["方案（50万元）", "训练", "留出", "重点期", "完整", "胜率", "回撤", "PF", "平均仓位"],
        [
            ["改进前主板基准", "+317.03%", "+46.28%", "+133.11%", "+510.05%", "56.78%", "10.64%", "2.232", "18.54%"],
            ["当前主板生产版", "+332.54%", "+57.24%", "+141.37%", "+580.13%", "56.76%", "11.57%", "2.123", "21.39%"],
            ["当前三板权限口径", "+322.21%", "+59.64%", "+143.40%", "+574.03%", "56.19%", "11.61%", "2.103", "21.62%"],
            ["正式行业双确认", "+329.10%", "+54.95%", "+135.99%", "+564.88%", "56.87%", "11.57%", "2.117", "21.32%"],
        ],
        [1980, 930, 930, 930, 930, 900, 900, 850, 1010],
        font_size=7.6,
    )
    insert_bullets_before(
        heading11,
        [
            "当前主板生产版相对改进前基准增加约70.08个百分点完整收益，留出期增加约10.96个百分点；代价是最大回撤增加约0.93个百分点、PF下降约0.109。按既定收益优先顺序，本轮接受这项交换。",
            "+580.13%是2018至2026年八年多的累计复合结果，折合年化约26.1%，绝不是年化580%，更不是年化200%。",
            "5万元三板口径由+381.67%提高到+451.19%，胜率55.32%，最大回撤11.33%，PF 2.054，说明小资金整手约束下仍有增益。",
            "正式证监会行业分类＋资金活跃代理只把胜率提高约0.12个百分点，却比当前方案少15.25个百分点完整收益，留出和重点期也更弱，所以没有接入生产。",
        ],
    )
    insert_paragraph_before(heading11, "10.9 执行与数据压力：收益提高不等于已经可以放心实盘", style="Heading 2", size=13, color=BLUE, bold=True)
    insert_table_before(
        doc,
        heading11,
        ["压力情景", "当前生产候选结果", "说明"],
        [
            ["50万元，额外10bp不利滑点", "+492.13%；回撤12.68%", "仍领先，但优势开始收窄"],
            ["50万元，额外20bp不利滑点", "+388.14%；回撤13.20%", "执行成本明显吞噬复利"],
            ["50万元，额外30bp不利滑点", "+303.28%；回撤14.04%", "只可作较差成交压力"],
            ["随机删除10%买入生命周期", "约+445%至+465%", "漏单会显著降低收益"],
            ["所有信号延迟一交易日", "+296.02%；回撤17.03%", "策略对执行时点敏感"],
            ["移除贡献最大的5只股票", "+346.63%", "少数大赢家贡献较集中"],
        ],
        [2850, 2450, 4060],
        font_size=8.5,
    )
    insert_paragraph_before(
        heading11,
        "结论：新版本可以继续用于模拟盘前向观察，但实际滑点、漏单率和数据延迟必须单独记录。历史收益提升不能替代实盘成交验证；若长期接近20bp不利滑点或频繁延迟一天，回测优势会被大幅削弱。",
    )

    # 限制表补入最新数据边界。
    limitations = find_table(doc, "限制")
    append_table_row(
        limitations,
        ["涨停活跃度近似", "除权、ST状态变化和板块涨停比例可能误判", "后续换成交易所逐日真实涨跌停价表"],
        font_size=8.5,
    )
    append_table_row(
        limitations,
        ["同群共振代理", "共同涨跌不等于正式行业或真实资金流入", "只用于相对A/B；订单界面明确显示为同群，不冒充行业资金"],
        font_size=8.5,
    )
    append_table_row(
        limitations,
        ["正式行业历史快照", "买点覆盖96.35%，但标签最长滞后859天", "当前不接生产；取得完整逐日成分和真实资金流后再测"],
        font_size=8.5,
    )

    # 冻结参数表与当前快照。
    frozen = find_table_headers(doc, ["参数", "值", "说明"])
    for row in frozen.rows[1:]:
        if row.cells[0].text.strip() == "新板仓位尺度":
            set_cell_text(row.cells[2], "计划风险约≤0.25%，仓位约≤5.00%", size=8.6)
    append_table_row(frozen, ["单票仓位硬上限", "20%", "所有活跃度乘数计算后的最终上限"], font_size=8.6)
    append_table_row(frozen, ["普通技术信号", "×1.75", "不改变技术排序，只提高已有信号预算"], font_size=8.6)
    append_table_row(frozen, ["持续活跃", "252日涨停≥6；近22日≥1", "不使用历史同花顺热度代理"], font_size=8.6)
    append_table_row(frozen, ["活跃但孤立", "×1.60", "同群未确认时降低孤立脉冲预算"], font_size=8.6)
    append_table_row(frozen, ["活跃且同群确认", "×2.00", "同群20日收益中位数≥0%，MA20宽度≥70%"], font_size=8.6)
    append_table_row(frozen, ["强牛附加 / 总上限", "×1.10 / ×2.20", "仅强牛且当日有买入信号时附加"], font_size=8.6)
    update_snapshot_table(doc)

    sources = find_table(doc, "文件")
    for row in sources.rows[1:]:
        if row.cells[0].text.strip() == "reports/final_recent_priority_validation.json":
            set_cell_text(row.cells[1], "+440.40%的2026-08-14历史基线、重点期、留出期与逐年结果", size=8.5)
    append_table_row(sources, ["pa_rule_engine/activity_overlay.py", "涨停活跃度、T-1同群共振、强牛仓位附加与审计字段"], font_size=8.5)
    append_table_row(sources, ["docs/收益提升七方向完整测试结论_2026-08-20.md", "+580.13%主板生产候选、三板/5万元、滑点和集中度压力"], font_size=8.5)
    append_table_row(sources, ["docs/正式行业强度与个股活跃双确认测试_2026-08-20.md", "正式行业96组参数测试与不接入生产的结论"], font_size=8.5)
    append_table_row(sources, ["reports/official_industry_activity_confirmation_search.json", "正式行业分类、资金活跃代理、覆盖率及完整原始指标"], font_size=8.5)

    # 版本记录放在附录结尾。
    insert_paragraph_before(
        find_paragraph(doc, "12.4 版本治理建议"),
        "",
        size=1,
    )
    doc.add_heading("12.5 版本2.3更新摘要", level=2)
    for item in (
        "应用18只持仓、20%单票硬上限和普通/活跃/同群/强牛四层仓位乘数。",
        "明确同群共振是T-1历史相关性代理，不是正式行业分类，也不是真实资金净流入。",
        "补充主板+580.13%、三板+574.03%、5万元+451.19%及滑点、漏单、延迟和收益集中度压力结果。",
        "记录正式行业双确认未超过当前方案，暂不进入生产。",
        "补充净值曲线仅在连续竞价定时采样、分钟压缩、窗口滑动和订单活跃度审计字段。",
    ):
        paragraph = doc.add_paragraph(style="List Bullet")
        set_run_font(paragraph.add_run(item))

    props = doc.core_properties
    props.title = "PA量化平台完整说明书（2026-08-20更新版）"
    props.subject = "严格单策略切换、五个子策略、活跃度分层仓位、模拟订单与风险控制"
    props.comments = "基于2026-08-20当前生产代码、数据库状态、收益扩张与正式行业双确认测试编制"
    doc.save(OUTPUT)
    print(OUTPUT)


if __name__ == "__main__":
    build()
