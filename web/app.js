const state = {
  data: null,
  loading: false,
  activeView: 'overview',
  quoteName: '',
  dirtySettings: new Set(),
  savingSettings: new Set(),
  resetAccount: { dirty: false, saving: false },
  equityView: { range: '1h', endIndex: null, followLatest: true },
};
const AUTOMATIC_STRATEGY_KEY = 'strict_single_cash_gate_405';
const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];

document.addEventListener('DOMContentLoaded', () => {
  bindNavigation();
  bindActions();
  loadDashboard(true);
  setInterval(() => loadDashboard(false), 3000);
});

async function api(path, options = {}) {
  const init = { headers: { 'Content-Type': 'application/json' }, ...options };
  const response = await fetch(path, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(payload.error || `请求失败 (${response.status})`);
  return payload;
}

async function loadDashboard(showErrors = false) {
  if (state.loading) return;
  state.loading = true;
  try {
    state.data = await api('/api/dashboard');
    renderAll();
  } catch (error) {
    if (showErrors) toast('连接失败', error.message, 'error');
  } finally {
    state.loading = false;
  }
}

function bindNavigation() {
  $$('.nav-item').forEach(button => button.addEventListener('click', () => switchView(button.dataset.view)));
  $$('[data-goto]').forEach(button => button.addEventListener('click', () => switchView(button.dataset.goto)));
  $('#mobileMenu').addEventListener('click', () => $('.sidebar').classList.toggle('open'));
  $$('.segmented [data-order-tab]').forEach(button => button.addEventListener('click', () => {
    $$('.segmented [data-order-tab]').forEach(item => item.classList.toggle('active', item === button));
    $$('.order-tab').forEach(tab => tab.classList.toggle('active', tab.id === `tab-${button.dataset.orderTab}`));
  }));
}

function switchView(view) {
  const titles = {
    overview: ['模拟交易总览', '账户表现 / 市场机会 / 风险控制'],
  radar: ['权限内A股市场雷达', '日K规则扫描 / Top 10 / 单股即时分析'],
    paper: ['模拟交易中心', '资金管理 / 条件挂单 / 自动止盈止损'],
    orders: ['订单与成交', '模拟委托 / 成交明细 / 系统日志'],
    analytics: ['绩效分析', '净值表现 / 盈亏分布 / 风险指标'],
    settings: ['策略与系统设置', '策略选择 / 市场推荐 / 模拟风控'],
  };
  state.activeView = view;
  $$('.nav-item').forEach(item => item.classList.toggle('active', item.dataset.view === view));
  $$('.view').forEach(item => item.classList.toggle('active', item.id === `view-${view}`));
  $('#pageTitle').textContent = titles[view][0];
  $('#pageSubtitle').textContent = titles[view][1];
  $('.sidebar').classList.remove('open');
  if (view === 'analytics' || view === 'overview') requestAnimationFrame(renderCharts);
}

function bindActions() {
  $('#refreshBtn').addEventListener('click', () => loadDashboard(true));
  $('#scanBtn').addEventListener('click', startScan);
  $('#radarScanBtn').addEventListener('click', startScan);
  $('#syncSignalsBtn').addEventListener('click', syncSignals);
  $('#autoToggle').addEventListener('change', event => setAuto(event.target.checked));
  $('#paperAutoBtn').addEventListener('click', () => setAuto(!state.data?.account?.auto_enabled));
  $('#strategyAutoToggle').addEventListener('change', toggleAutomaticStrategy);
  $('#analyzeForm').addEventListener('submit', analyzeSymbol);
  $('#quoteBtn').addEventListener('click', getQuote);
  $('#orderForm').addEventListener('submit', submitOrder);
  $('#settingsForm').addEventListener('submit', saveSettings);
  $('#settingsForm').addEventListener('input', event => {
    if (event.target?.id) state.dirtySettings.add(event.target.id);
  });
  ['settingStrictSwitch', 'settingChinext', 'settingStarMarket', 'settingT1']
    .forEach(id => $(`#${id}`).addEventListener('change', saveSettingToggle));
  $('#resetAccountBtn').addEventListener('click', () => $('#confirmModal').classList.add('open'));
  $('#resetCash').addEventListener('input', () => { state.resetAccount.dirty = true; });
  $('[data-modal-close]').addEventListener('click', () => $('#confirmModal').classList.remove('open'));
  $('#confirmResetBtn').addEventListener('click', resetAccount);
  $('#confirmModal').addEventListener('click', event => {
    if (event.target.id === 'confirmModal') event.currentTarget.classList.remove('open');
  });
  $$('input[name="side"]').forEach(input => input.addEventListener('change', updateOrderSide));
  $('#orderType').addEventListener('change', updateOrderSide);
  ['#orderPrice', '#orderQuantity'].forEach(id => $(id).addEventListener('input', updateEstimate));
  document.addEventListener('click', handleDelegatedClick);
  $$('[data-equity-range] button').forEach(button => button.addEventListener('click', () => {
    state.equityView.range = button.dataset.range;
    state.equityView.followLatest = true;
    state.equityView.endIndex = null;
    renderCharts();
  }));
  ['#equityScroll', '#analyticsEquityScroll'].forEach(selector => $(selector).addEventListener('input', event => {
    const max = Number(event.target.max || 0);
    state.equityView.endIndex = Number(event.target.value || 0);
    state.equityView.followLatest = state.equityView.endIndex >= max;
    renderCharts();
  }));
  $$('[data-equity-latest]').forEach(button => button.addEventListener('click', () => {
    state.equityView.followLatest = true;
    state.equityView.endIndex = null;
    renderCharts();
  }));
  bindEquityChartHover($('#equityChart'), $('#equityTooltip'));
  bindEquityChartHover($('#analyticsEquityChart'), $('#analyticsEquityTooltip'));
  window.addEventListener('resize', debounce(renderCharts, 120));
}

function renderAll() {
  if (!state.data) return;
  renderHeader();
  renderMetrics();
  renderAllocation();
  renderRadar();
  renderSignals();
  renderPositions();
  renderOrders();
  renderTrades();
  renderEvents();
  renderPaperAccount();
  renderAnalytics();
  renderSettings();
  renderStrategyControl();
  requestAnimationFrame(renderCharts);
}

function renderHeader() {
  const { account, scan_status: status, engine, strategy_control: strategyControl } = state.data;
  const automatic = Boolean(strategyControl?.automatic_mode) || strategyControl?.active_key === AUTOMATIC_STRATEGY_KEY;
  setText('#activeStrategy', automatic ? '自动' : (engine.strategy_name || engine.profile || '规则策略'));
  $('#strategyCard').title = `${Object.values(engine.strategy_stack || {}).join(' · ')} · 当前推荐：${strategyControl?.recommendation?.label || '暂无'}；${strategyControl?.recommendation?.reason || ''}`;
  renderMarketRegime();
  renderRealtimeState();
  $('#autoToggle').checked = Boolean(account.auto_enabled);
  $('#autoText').textContent = account.auto_enabled ? '运行中' : '已暂停';
  $('#autoText').className = account.auto_enabled ? 'positive' : '';
  $('#paperAutoBtn').textContent = account.auto_enabled ? '暂停自动交易' : '启用自动交易';
  const banner = $('#scanBanner');
  const bannerState = scanBannerState(status);
  banner.classList.toggle('running', Boolean(status.running));
  banner.classList.toggle('warning', bannerState.warning);
  $('#scanMessage').textContent = bannerState.title;
  $('#scanMeta').textContent = bannerState.message;
  [$('#scanBtn'), $('#radarScanBtn')].forEach(button => {
    button.disabled = Boolean(status.running);
    button.lastChild.textContent = status.running ? '扫描中' : button.id === 'scanBtn' ? '立即扫描' : '重新扫描';
  });
}

function scanBannerState(status) {
  const issues = (status.background_checks || []).filter(item => item.error);
  const failed = ['error', 'data_error'].includes(status.stage);
  const warning = failed || issues.length > 0 || status.stage === 'partial';
  let title = status.running ? '规则引擎正在工作' : '规则引擎已就绪';
  if (failed) title = status.stage === 'data_error' ? '行情获取异常 · 等待重试' : '扫描未完成';
  else if (issues.length) title = status.running ? '扫描中 · 部分检查异常' : '自动检查异常 · 等待重试';
  else if (status.stage === 'partial') title = '扫描完成 · 部分股票失败';
  const details = issues.map(item => `${item.name}：${item.error}${item.retry_at ? `（${item.retry_at.slice(11, 19)}后重试）` : ''}`);
  const message = [status.message || '等待下一次日K扫描', ...details].join('；');
  return { title, message, warning };
}

function renderRealtimeState() {
  const realtime = state.data?.realtime || {};
  const card = $('#quoteStateCard');
  ['quote-loading', 'quote-live', 'quote-closed', 'quote-error'].forEach(name => card.classList.remove(name));
  const isTrading = realtime.market_status === 'trading';
  const requested = Number(realtime.requested || 0);
  const received = Number(realtime.received || 0);
  const hasError = Boolean(String(realtime.error || '').trim());
  // 休市或当前没有持仓、挂单需要报价，都是正常状态，不能因为
  // available=false 就误报“行情异常”。只有交易时段确实拉取失败才报警。
  const status = !isTrading
    ? 'closed'
    : requested === 0 && !hasError
      ? 'live'
      : realtime.available && !hasError
        ? 'live'
        : 'error';
  card.classList.add(`quote-${status}`);
  const label = status === 'closed'
    ? '休市快照'
    : status === 'error'
      ? '行情异常'
      : requested === 0
        ? '行情待命'
        : '实时更新中';
  setText('#quoteStateText', label);
  const meta = realtime.latest_trade_time
    ? `${clockTime(realtime.latest_trade_time)} · ${received}/${requested}`
    : !isTrading
      ? '当前休市 · 无需盘中报价'
      : requested === 0
        ? '暂无持仓或挂单需要报价'
        : `行情接收 ${received}/${requested}`;
  setText('#quoteStateMeta', meta);
  card.title = realtime.error || `${realtime.source || '腾讯主用 / 东方财富备用'}；会有少量延迟，不是交易所直接推送的每笔成交`;
}

function renderMarketRegime() {
  const regime = state.data?.market_regime || {};
  const regimeState = ['bull', 'sideways', 'bear'].includes(regime.public_state) ? regime.public_state : 'unknown';
  const label = regime.public_label || '数据不足';
  const classes = ['regime-bull', 'regime-sideways', 'regime-bear', 'regime-normal', 'regime-transition', 'regime-systemic_bear', 'regime-unknown'];
  const card = $('#marketRegimeCard');
  classes.forEach(name => card.classList.remove(name));
  card.classList.add(`regime-${regimeState}`);
  card.title = plainLanguage(regime.public_reason || regime.reason || 'A500市场状态');
  setText('#marketRegimeText', label);
  setText(
    '#marketRegimeMeta',
    regime.entry_ma_blocked
      ? `A500 · 低于20日均价，暂停开仓`
      : regime.date ? `A500 · ${String(regime.date).slice(5)}` : 'A500 · 日K'
  );

  const badge = $('#riskStateBadge');
  classes.forEach(name => badge.classList.remove(name));
  badge.classList.add(`regime-${regimeState}`);
  badge.querySelector('b').textContent = label;
  setText('#riskMarketState', label);
  const policy = regime.policy || {};
  const policyText = regime.entry_ma_blocked
    ? 'A500前一日收盘低于近20日平均价格 · 暂停买入'
    : regimeState === 'bull'
    ? '牛市状态 · 按策略原规则'
    : regimeState === 'sideways'
      ? regime.transition_active
        ? `震荡状态 · 内部缓冲：${policy.trend_pullback || '高分半仓'}`
        : '震荡状态 · 优先横盘轮动'
      : regimeState === 'bear'
        ? '禁止新仓 · 收紧已有持仓'
        : '暂停自动开仓';
  setText('#riskMarketPolicy', policyText);
  $('#riskMarketState').className = regimeState === 'bull' ? 'positive' : regimeState === 'sideways' ? 'warning-text' : regimeState === 'bear' ? 'negative' : '';
}

function renderMetrics() {
  const a = state.data.account;
  const p = state.data.performance;
  setText('#kpiEquity', money(a.equity));
  setText('#kpiEquitySub', `初始资金 ${money(a.initial_cash)}`);
  setPnl('#kpiPnl', a.total_pnl, true);
  const returnNode = $('#kpiReturn');
  returnNode.textContent = `收益率 ${signed(a.return_pct, 2)}%`;
  returnNode.className = signClass(a.return_pct);
  setText('#kpiDrawdown', `${num(p.max_drawdown_pct, 2)}%`);
  setText('#kpiProfitFactor', profitFactor(p.profit_factor));
  setText('#kpiWinRate', `${num(p.win_rate, 2)}%`);
  setText('#kpiWinLoss', `胜 ${p.wins} / 负 ${p.losses}`);
  setText('#kpiCash', money(a.cash));
  setText('#kpiCashRatio', `现金占比 ${num(p.cash_ratio, 1)}%`);
  setText('#kpiPositions', a.position_count);
  setText('#kpiMarketValue', `持仓市值 ${money(a.market_value)}`);
  setText('#kpiPending', a.pending_order_count);
  setText('#riskPerTrade', `${num(state.data.settings.risk_per_trade_pct * 100, 2)}%`);
  setText('#riskMaxPosition', `${num(state.data.settings.max_position_pct * 100, 2)}%`);
  setText('#riskMaxCount', `${state.data.settings.max_positions}只`);
  const activityOverlay = state.data.engine?.activity_position_overlay || {};
  const activityLatest = activityOverlay.latest || {};
  const volumeSurge = activityOverlay.volume_surge || {};
  const activityText = activityOverlay.enabled
    ? `普通×${num(activityOverlay.base_multiplier || 1, 2)} · 活跃孤立×${num(activityOverlay.hot_multiplier || 1, 2)} · 同群确认×${num(activityOverlay.peer_confirmed_multiplier || 1, 2)}${activityLatest.strong_bull ? ' · 强牛再×1.10' : ''}${volumeSurge.sizing_multiplier ? ` · 趋势/小市值倍量再×${num(volumeSurge.sizing_multiplier, 2)}` : ''}${activityLatest.as_of ? ` · 本轮同群确认${activityLatest.peer_confirmed || 0}/${activityLatest.eligible || 0}只 · 倍量${activityLatest.volume_surge || 0}/${activityLatest.volume_eligible || 0}只` : ''}`
    : '仅在总策略自动运行时启用';
  setText('#riskActivitySizing', activityText);
  const usage = a.equity ? a.market_value / a.equity * 100 : 0;
  $('#riskUsage').textContent = `${num(usage, 0)}%`;
  $('#riskRing').style.background = `conic-gradient(var(--green) 0 ${Math.min(100, usage)}%,#edf0f5 ${Math.min(100, usage)}% 100%)`;
}

function renderAllocation() {
  const { account, positions } = state.data;
  setText('#donutEquity', compactMoney(account.equity));
  const colors = ['#6255e7', '#0ab58b', '#3b82f6', '#f4a42c', '#ef5267', '#8b7cf6'];
  const parts = [{ name: '现金', value: account.cash }, ...positions.slice(0, 5).map(item => ({ name: item.name, value: item.market_value }))];
  const total = Math.max(1, parts.reduce((sum, item) => sum + item.value, 0));
  let cursor = 0;
  const stops = [];
  parts.forEach((part, index) => {
    const end = cursor + part.value / total * 100;
    stops.push(`${colors[index % colors.length]} ${cursor}% ${end}%`);
    cursor = end;
  });
  if (cursor < 100) stops.push(`#edf0f5 ${cursor}% 100%`);
  $('#allocationDonut').style.background = `conic-gradient(${stops.join(',')})`;
  $('#allocationList').innerHTML = parts.slice(0, 4).map((part, index) => `
    <div class="allocation-item"><span><i style="background:${colors[index % colors.length]}"></i>${escapeHtml(part.name)}</span><strong>${num(part.value / total * 100, 1)}%</strong></div>
  `).join('');
}

function renderRadar() {
  const scan = state.data.latest_scan || {};
  const opportunities = scan.opportunities || [];
  setText('#navSignalCount', opportunities.length);
  setText('#radarUniverse', scan.universe_size || 0);
  setText('#radarAnalyzed', scan.analyzed || 0);
  $('#radarAnalyzed').title = `其中 ${scan.liquidity_filtered || 0} 只因上一完整交易日成交额不足而不进入选股评分；不会再用早盘未走完的成交额缩小股票池。`;
  setText('#radarConfirmed', scan.confirmed || 0);
  setText('#radarErrors', scan.error_count || 0);
  setText('#scanTimeText', scan.stale_strategy ? `榜单属于${scan.strategy_label}，请重新扫描` : scan.scanned_at ? `最近扫描 ${formatTime(scan.scanned_at)}` : '尚未扫描');
  $('#syncSignalsBtn').disabled = Boolean(scan.stale_strategy);
  $('#topSignalPreview').innerHTML = opportunities.length ? opportunities.slice(0, 3).map((item, index) => {
    const a = item.analysis, plan = a.primary.plan;
    const q = a.realtime_quote;
    return `<div class="preview-signal"><div><strong>${index + 1}. ${escapeHtml(a.name)}</strong><em>${a.primary.score}</em></div><p>${a.symbol} · ${q?.quote_available ? `实时 ${price(q.price)} (${signed(q.pct_change,2)}%)` : `计划入场 ${price(plan.entry)}`} · 止损 ${price(plan.stop)}</p></div>`;
  }).join('') : emptyBox('暂无合格机会');
  const metrics = [
    ['扫描时间', scan.scanned_at ? shortDate(scan.scanned_at) : '—'],
      ['权限内股票池', scan.universe_size || 0],
    ['成功读取日线', scan.analyzed || 0],
    ['前日成交不足', scan.liquidity_filtered || 0],
    ['全部合格', scan.confirmed || 0],
    ['耗时', scan.duration_seconds ? `${num(scan.duration_seconds / 60, 1)} 分钟` : '—'],
  ];
  $('#scanMetricCards').innerHTML = metrics.map(([label, value]) => `<article><small>${label}</small><strong>${value}</strong></article>`).join('');
}

function renderSignals() {
  const scan = state.data.latest_scan || {}, items = scan.opportunities || [];
  $('#signalGrid').innerHTML = scan.stale_strategy ? `<div class="empty-state"><span>↻</span><strong>需要按${escapeHtml(state.data.strategy_control.active_label)}重新扫描</strong><p>旧榜单来自${escapeHtml(scan.strategy_label)}，系统不会把不同策略的候选混在一起。</p></div>` : items.length ? items.map((item, index) => signalCard(item, index)).join('') : `<div class="empty-state"><span>◎</span><strong>当前没有满足条件的机会</strong><p>规则不会为了凑满Top 10而降低标准。</p></div>`;
}

function signalCard(item, index) {
  const a = item.analysis, p = a.primary, plan = p.plan || {}, reasons = (p.reasons || []).slice(0, 3).map(plainLanguage).join('；');
  const quote = a.realtime_quote;
  const replaceTp2 = Boolean(state.data?.engine?.ma_trailing?.replace_tp2) && p.strategy === 'trend_pullback';
  return `<article class="signal-card" data-rank="${index + 1}">
    <div class="signal-top"><div class="signal-name"><div class="stock-logo">${a.symbol.slice(-2)}</div><div><h3>${escapeHtml(a.name)}</h3><p>${a.symbol} · ${escapeHtml(p.title)}</p></div></div><div class="score-ring">${p.score}</div></div>
    <div class="signal-plan"><div><small>触发买入</small><strong>${price(plan.entry)}</strong></div><div><small>保护价</small><strong class="red">${price(plan.stop)}</strong></div><div><small>第一盈利目标</small><strong class="positive">${price(plan.target1)}</strong></div><div><small>${replaceTp2 ? '第二目标已改为跟随退出' : '第二盈利目标'}</small><strong class="positive">${replaceTp2 ? '跌破5日均价' : price(plan.target2)}</strong></div></div>
    ${quote?.quote_available ? `<div class="signal-live"><span>实时</span><strong class="${signClass(quote.pct_change)}">${price(quote.price)} · ${signed(quote.pct_change,2)}%</strong><span>量 ${compactVolume(quote.volume)} · 额 ${compactAmount(quote.amount)}</span><small>${clockTime(quote.last_trade_time)}</small></div>` : ''}
    <p class="signal-reason">${escapeHtml(reasons || '全部规则条件通过')}。未触发不追价，出现失效条件则取消计划。</p>
    <div class="signal-foot"><span class="strategy-tag">${escapeHtml(p.strategy)}</span><button data-analyze-symbol="${a.symbol}">查看完整分析 →</button></div>
  </article>`;
}

function renderPositions() {
  const positions = state.data.positions || [];
  const rows = positions.map(positionRow).join('') || emptyRow(9, '暂无模拟持仓');
  $('#overviewPositions').innerHTML = rows;
  $('#paperPositions').innerHTML = positions.map(paperPositionRow).join('') || emptyRow(10, '暂无模拟持仓，可手动买入或同步规则信号');
}

function positionRow(p) {
  return `<tr><td>${stockCell(p)}</td><td>${p.quantity.toLocaleString()}股</td><td>${costPrice(p.avg_cost)}</td><td>${livePriceCell(p)}</td><td>${money(p.market_value)}</td><td class="${signClass(p.unrealized_pnl)}">${signedMoney(p.unrealized_pnl)}<br><small>${signed(p.pnl_pct,2)}%</small></td><td class="red">${optionalPrice(p.stop_loss)}</td><td>${optionalPrice(p.target1)} / ${optionalPrice(p.target2)}</td><td>${escapeHtml(strategyName(p.strategy))}</td></tr>`;
}

function paperPositionRow(p) {
  const available = Number(p.available_sell_quantity ?? p.sellable_quantity ?? p.quantity);
  const sellable = Number(p.sellable_quantity ?? p.quantity);
  const blocked = available <= 0;
  const t1Locked = Boolean(p.t1_locked) && sellable <= 0;
  const statusText = t1Locked ? 'T+1锁定' : blocked ? '已有卖单' : '模拟平仓';
  const statusTitle = t1Locked ? 'T+1限制：今天没有可卖数量' : blocked ? '可卖数量已被其他卖单占用' : '';
  return `<tr><td>${stockCell(p)}</td><td>${p.quantity.toLocaleString()}股<br><small class="${blocked ? 'red' : 'green'}">可卖 ${sellable.toLocaleString()}股 · 可新挂 ${available.toLocaleString()}股</small></td><td>${costPrice(p.avg_cost)}</td><td>${livePriceCell(p)}</td><td>${money(p.market_value)}</td><td class="${signClass(p.unrealized_pnl)}">${signedMoney(p.unrealized_pnl)}<br><small>${signed(p.pnl_pct,2)}%</small></td><td class="red">${optionalPrice(p.stop_loss)}</td><td>${optionalPrice(p.target1)}</td><td>${optionalPrice(p.target2)}</td><td><button class="mini-action danger" data-close-position="${p.symbol}" ${blocked ? `disabled title="${statusTitle}"` : ''}>${statusText}</button></td></tr>`;
}

function renderOrders() {
  const orders = state.data.orders || [];
  const pending = orders.filter(order => ['NEW', 'PENDING'].includes(order.status));
  $('#pendingOrders').innerHTML = pending.map(order => `<tr><td>#${order.id}</td><td>${stockCell(order)}</td><td class="${order.side === 'BUY' ? 'positive' : 'negative'}">${sideName(order.side)}</td><td>${sourceName(order.source)}</td><td>${order.quantity.toLocaleString()}股</td><td>${conditionRule(order)}${order.quote_available ? `<br><small>当前 ${price(order.live_price)}</small>` : ''}${activityOrderText(order)}</td><td class="red">${optionalPrice(order.stop_loss)}</td><td>${optionalPrice(order.target1)} / ${optionalPrice(order.target2)}</td><td>${order.signal_score ?? '—'}</td><td>${formatTime(order.created_at)}</td><td><button class="mini-action danger" data-cancel-order="${order.id}">撤单</button></td></tr>`).join('') || emptyRow(11, '没有待触发模拟订单');
  $('#orderHistory').innerHTML = orders.map(order => `<tr><td>#${order.id}</td><td>${formatTime(order.created_at)}</td><td>${stockCell(order)}</td><td class="${order.side === 'BUY' ? 'positive' : 'negative'}">${sideName(order.side)}</td><td>${orderTypeName(order.order_type)}</td><td>${order.quantity.toLocaleString()}</td><td>${price(order.trigger_price || order.requested_price)}</td><td><span class="status-pill status-${order.status}">${statusName(order.status)}</span></td><td>${sourceName(order.source)}</td><td>${escapeHtml(plainLanguage(order.message || '—'))}</td></tr>`).join('') || emptyRow(10, '暂无委托记录');
}

function activityOrderText(order) {
  if (order.side !== 'BUY' || !order.activity_label) return '';
  const multiplier = Number(order.sizing_multiplier || 1);
  const details = [];
  if (order.activity_annual_limit_ups !== null && order.activity_annual_limit_ups !== undefined) details.push(`年内涨停${order.activity_annual_limit_ups}次`);
  if (order.activity_recent_limit_ups !== null && order.activity_recent_limit_ups !== undefined) details.push(`近月${order.activity_recent_limit_ups}次`);
  if (order.activity_peer_count) details.push(`同群${order.activity_peer_count}只`);
  if (order.activity_peer_median_return20_pct !== null && order.activity_peer_median_return20_pct !== undefined) details.push(`同群20日中位${num(order.activity_peer_median_return20_pct, 1)}%`);
  if (order.activity_peer_breadth !== null && order.activity_peer_breadth !== undefined) details.push(`同群上涨宽度${num(Number(order.activity_peer_breadth) * 100, 0)}%`);
  if (order.activity_strong_bull_boosted) details.push('强牛加成');
  if (order.activity_volume_surge) {
    details.push(`近${order.activity_volume_recent_days || 7}日倍量${order.activity_volume_surge_days || 1}天`);
    if (order.activity_volume_surge_max_ratio) details.push(`最大${num(order.activity_volume_surge_max_ratio, 2)}倍`);
  }
  return `<br><small title="${escapeHtml(details.join(' · '))}">${escapeHtml(order.activity_label)} · 原仓位×${num(multiplier, 2)}</small>`;
}

function renderTrades() {
  const trades = state.data.trades || [];
  $('#tradeHistory').innerHTML = trades.map(t => `<tr><td>${formatTime(t.traded_at)}</td><td>${stockCell(t)}</td><td class="${t.side === 'BUY' ? 'positive' : 'negative'}">${sideName(t.side)}</td><td>${price(t.price)}</td><td>${t.quantity.toLocaleString()}</td><td>${money(t.gross_amount)}</td><td>${money(t.commission)}</td><td>${money(t.stamp_duty)}</td><td class="${signClass(t.realized_pnl)}">${t.side === 'SELL' ? signedMoney(t.realized_pnl) : '—'}</td><td>${escapeHtml(plainLanguage(t.reason))}</td></tr>`).join('') || emptyRow(10, '暂无模拟成交');
}

function renderEvents() {
  const events = state.data.events || [];
  $('#eventHistory').innerHTML = events.length ? events.map(event => `<div class="event-item ${event.level}"><span class="event-bullet"></span><div><strong>${escapeHtml(event.category)}</strong><p>${escapeHtml(plainLanguage(event.message))}</p></div><time>${formatTime(event.created_at)}</time></div>`).join('') : `<div class="empty-state"><strong>暂无系统日志</strong></div>`;
}

function renderPaperAccount() {
  const a = state.data.account;
  setText('#paperInitialCash', money(a.initial_cash));
  setText('#paperEquity', money(a.equity));
  const ret = $('#paperReturn'); ret.textContent = `${signed(a.return_pct,2)}%`; ret.className = signClass(a.return_pct);
  setText('#paperCash', money(a.cash));
  setText('#paperMarketValue', money(a.market_value));
  setPnl('#paperRealized', a.realized_pnl);
  setPnl('#paperUnrealized', a.unrealized_pnl);
  const safeBackend = supportsDeferredOrders();
  $('#submitOrderBtn').disabled = !safeBackend;
  $('#submitOrderBtn').title = safeBackend ? '' : '后端仍是旧版本，请先重启看板';
}

function renderAnalytics() {
  const p = state.data.performance;
  setText('#analyticsTrades', p.closed_trades);
  setText('#analyticsAvgWin', money(p.average_win));
  setText('#analyticsAvgLoss', money(p.average_loss));
  setText('#analyticsPF', profitFactor(p.profit_factor));
  setText('#analyticsDD', `${num(p.max_drawdown_pct,2)}%`);
}

function renderSettings() {
  const s = state.data.settings;
  const value = (id, next) => {
    if (!state.dirtySettings.has(id) && !state.savingSettings.has(id)) $(`#${id}`).value = next;
  };
  const checked = (id, next) => {
    if (!state.dirtySettings.has(id) && !state.savingSettings.has(id)) $(`#${id}`).checked = Boolean(next);
  };
  value('settingRisk', num(s.risk_per_trade_pct * 100, 2));
  value('settingPosition', num(s.max_position_pct * 100, 2));
  value('settingMaxPositions', s.max_positions);
  checked('settingStrictSwitch', s.strict_switch_protection !== false);
  checked('settingChinext', s.chinext_enabled);
  checked('settingStarMarket', s.star_market_enabled);
  value('settingCommission', num(s.commission_rate * 100, 4));
  value('settingMinCommission', s.min_commission);
  value('settingStamp', num(s.stamp_duty_rate * 100, 4));
  value('settingSlippage', s.slippage_bps);
  value('settingTp1Exit', num(s.tp1_exit_pct * 100, 0));
  value('settingBreakevenR', num(s.breakeven_trigger_r, 2));
  value('settingHardStopLoss', num(s.hard_stop_loss_pct, 2));
  value('settingHardStopAtr', num(s.hard_stop_atr_multiple, 2));
  checked('settingT1', s.enforce_t1);
  const resetCash = $('#resetCash');
  if (
    !state.resetAccount.dirty
    && !state.resetAccount.saving
    && document.activeElement !== resetCash
  ) {
    resetCash.value = state.data.account.initial_cash;
  }
}

function renderStrategyControl() {
  const control = state.data.strategy_control || {}, recommendation = control.recommendation || {}, environment = state.data.strategy_environment || {};
  const router = control.portfolio_router || {};
  const automatic = Boolean(control.automatic_mode) || control.active_key === AUTOMATIC_STRATEGY_KEY;
  $('#strategyAutoToggle').checked = automatic;
  $('#strategyAutoToggle').disabled = Boolean(state.data.scan_status?.running);
  setText('#strategyAutoText', automatic ? '总策略接管' : '手动选择');
  const automaticStatus = router.status_label || state.data.engine.execution_strategy_label || '等待市场数据';
  setText('#strategyEnvironment', automatic ? `自动判断 · ${automaticStatus}` : `手动运行 · ${control.active_label || '未选择'}`);
  const box = $('#strategyRecommendation');
  box.classList.toggle('pause', !recommendation.key);
  const recommendationTitle = recommendation.title || (recommendation.key ? `总策略建议：${recommendation.label}` : (recommendation.label || '暂不推荐'));
  box.innerHTML = `<strong>${escapeHtml(recommendationTitle)}</strong><p>${escapeHtml(plainLanguage(recommendation.reason || '暂无可靠推荐理由'))}</p>`;
  const cards = (control.strategies || []).filter(item => item.key !== AUTOMATIC_STRATEGY_KEY).map(item => `<article class="strategy-choice ${item.active ? 'active' : ''} ${item.recommended ? 'recommended' : ''} ${item.component ? 'component-strategy' : ''} ${item.auto_selected ? 'auto-selected' : ''}">
    <div class="strategy-choice-head"><h3>${escapeHtml(item.label)}</h3><div class="strategy-card-badges">${item.auto_selected ? '<span class="auto-selected-badge">自动正在使用</span>' : ''}${item.recommended ? '<span class="recommended-badge">推荐</span>' : ''}</div></div><span class="environment">${escapeHtml(plainLanguage(item.environment))}</span><p>${escapeHtml(plainLanguage(item.summary))}</p>
    <ul>${[...(item.entry_rules || []), ...(item.exit_rules || [])].map(rule => `<li>${escapeHtml(plainLanguage(rule))}</li>`).join('')}</ul>
    <div class="evidence">${escapeHtml(plainLanguage(item.evidence))}</div>
    <button class="button ${item.active ? 'active-strategy' : 'secondary'}" data-strategy-key="${item.key}" ${item.active ? 'disabled' : ''}>${item.active ? '当前手动运行' : '手动切换到此策略'}</button>
  </article>`).join('');
  const reserved = `<article class="strategy-choice strategy-reserved"><span class="reserved-icon">＋</span><h3>预留策略位</h3><span class="environment">留给下一套通过验证的策略</span><p>这里只预留界面位置，不会偷偷放入未经回测的规则。</p><div class="evidence">新策略完成训练期、测试期和交易成本复核后再接入。</div><button class="button secondary" disabled>等待新策略</button></article>`;
  $('#strategyCards').innerHTML = cards + reserved;
  const confirmationText = (router.confirmations || []).map(item => `${plainLanguage(item.label)}（${item.days}/${item.required_days}）`).join('；');
  const evaluationText = router.evaluation_date ? `判断数据日：${router.evaluation_date}。` : '';
  setText('#strategySwitchNote', automatic ? `${plainLanguage(control.switch_affects || '')} ${evaluationText}自动开关开启时，总策略会在扫描后决定运行策略。${confirmationText ? ` 当前换挡缓冲：${confirmationText}。` : ''}` : '当前为手动模式；切换只撤销旧策略未成交买单，已有持仓与卖出保护继续有效。');
}

async function toggleAutomaticStrategy(event) {
  const enabled = event.target.checked;
  if (enabled && !confirm('开启自动后，系统会按冻结规则选择唯一子策略或暂停新开仓；旧自动挂单会撤销，旧策略自动仓会按规则整理。确定开启？')) {
    event.target.checked = false;
    return;
  }
  event.target.disabled = true;
  try {
    const control = state.data?.strategy_control || {};
    let result;
    if (typeof control.automatic_mode === 'boolean') {
      result = await api('/api/strategy/automatic', { method: 'POST', body: JSON.stringify({ enabled }) });
    } else {
      const manualFallback = control.manual_fallback_key || 'trend_pullback';
      result = await api('/api/strategy', { method: 'POST', body: JSON.stringify({ key: enabled ? AUTOMATIC_STRATEGY_KEY : manualFallback }) });
      await api('/api/scan', { method: 'POST', body: JSON.stringify({ import_signals: Boolean(state.data?.account?.auto_enabled) }) });
    }
    toast(enabled ? '自动已开启' : '已切回手动策略', enabled ? '自动规则已接管，并开始重新计算市场状态与运行策略。' : `已恢复手动运行${result.active_label}，并开始重新扫描。`, 'success');
    await loadDashboard();
  } catch (error) {
    event.target.checked = !enabled;
    event.target.disabled = false;
    toast('自动策略切换失败', error.message, 'error');
  }
}

function renderCharts() {
  if (!state.data) return;
  const curve = state.data.equity_curve || [];
  const showCurve = curve.length > 1;
  $('#equityEmpty').style.display = showCurve ? 'none' : 'grid';
  const windowed = equityChartWindow(curve);
  syncEquityChartControls(curve, windowed);
  const initialCash = Number(state.data?.account?.initial_cash || 0);
  drawLineChart($('#equityChart'), windowed.points, '#6255e7', initialCash);
  drawLineChart($('#analyticsEquityChart'), windowed.points, '#6255e7', initialCash);
  const sells = (state.data.trades || []).filter(item => item.side === 'SELL').slice().reverse();
  drawBarChart($('#tradePnlChart'), sells.map(item => Number(item.realized_pnl)));
}

function equityChartWindow(curve) {
  const points = curve
    .map((item, index) => ({ ...item, _index: index, equity: Number(item.equity), _time: new Date(item.recorded_at).getTime() }))
    .filter(item => Number.isFinite(item.equity) && Number.isFinite(item._time));
  if (!points.length) return { points: [], endIndex: 0, sourceEndIndex: 0, label: '暂无净值记录' };
  const sourceEndIndex = points.length - 1;
  const requestedEnd = state.equityView.followLatest || state.equityView.endIndex == null
    ? sourceEndIndex
    : Math.max(0, Math.min(sourceEndIndex, Number(state.equityView.endIndex)));
  state.equityView.endIndex = requestedEnd;
  const end = points[requestedEnd];
  let startIndex = 0;
  if (state.equityView.range === 'today') {
    const endDate = new Date(end._time);
    const dayStart = new Date(endDate.getFullYear(), endDate.getMonth(), endDate.getDate()).getTime();
    startIndex = points.findIndex((item, index) => index <= requestedEnd && item._time >= dayStart);
    if (startIndex < 0) startIndex = requestedEnd;
  } else if (state.equityView.range !== 'all') {
    const duration = state.equityView.range === '30m' ? 30 * 60 * 1000 : 60 * 60 * 1000;
    const threshold = end._time - duration;
    startIndex = points.findIndex((item, index) => index <= requestedEnd && item._time >= threshold);
    if (startIndex < 0) startIndex = requestedEnd;
  }
  let visible = points.slice(startIndex, requestedEnd + 1);
  if (visible.length === 1 && startIndex > 0) {
    const previous = points[startIndex - 1];
    const maxContextGap = state.equityView.range === '30m' ? 60 * 60 * 1000 : 2 * 60 * 60 * 1000;
    if (state.equityView.range === 'all' || end._time - previous._time <= maxContextGap) visible = [previous, ...visible];
  }
  const first = visible[0] || end;
  const label = `${chartTimeLabel(first.recorded_at, true)} – ${chartTimeLabel(end.recorded_at, false)} · ${visible.length} 个点`;
  return { points: visible, endIndex: requestedEnd, sourceEndIndex, label };
}

function syncEquityChartControls(curve, windowed) {
  $$('[data-equity-range] button').forEach(button => button.classList.toggle('active', button.dataset.range === state.equityView.range));
  ['#equityWindowLabel', '#analyticsEquityWindowLabel'].forEach(selector => setText(selector, windowed.label));
  ['#equityScroll', '#analyticsEquityScroll'].forEach(selector => {
    const input = $(selector);
    input.max = String(Math.max(0, windowed.sourceEndIndex));
    input.value = String(Math.max(0, windowed.endIndex));
    input.disabled = curve.length < 2 || state.equityView.range === 'all';
  });
  $$('[data-equity-latest]').forEach(button => { button.disabled = state.equityView.followLatest; });
}

async function startScan() {
  try {
    const result = await api('/api/scan', { method: 'POST', body: JSON.stringify({}) });
    toast(result.started ? '扫描已启动' : '扫描已经在运行', result.started ? '正在强制更新市场状态、运行策略并扫描权限内A股，页面会自动刷新进度。' : '不用重复点击，规则引擎没有偷懒。', 'success');
    await loadDashboard();
  } catch (error) { toast('启动失败', error.message, 'error'); }
}

async function syncSignals() {
  try {
    const result = await api('/api/signals/sync', { method: 'POST', body: '{}' });
    toast('信号已同步', `新增 ${result.created} 笔模拟条件单；重复持仓和超出风控的信号已跳过。`, 'success');
    await loadDashboard();
  } catch (error) { toast('同步失败', error.message, 'error'); }
}

async function setAuto(enabled) {
  try {
    const result = await api('/api/auto', { method: 'POST', body: JSON.stringify({ enabled }) });
    toast(enabled ? '自动模拟交易已启用' : '自动模拟交易已暂停', enabled ? `已从最新榜单创建 ${result.created || 0} 笔模拟条件单；盘中每30秒检查触发价，日线收盘后自动重扫。` : '现有持仓和挂单不会被删除，但暂停期间不会自动成交。', 'success');
    await loadDashboard();
  } catch (error) {
    $('#autoToggle').checked = !enabled;
    toast('切换失败', error.message, 'error');
  }
}

async function analyzeSymbol(event) {
  event.preventDefault();
  const symbol = $('#analyzeSymbol').value.trim();
  const timeframe = $('#analyzeTimeframe').value;
  $('#analysisResult').innerHTML = `<div class="empty-state"><span class="scan-indicator"></span><strong>正在读取行情并运行规则</strong></div>`;
  try {
    const result = await api(`/api/analyze?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}`);
    renderAnalysisResult(result);
  } catch (error) {
    $('#analysisResult').innerHTML = `<div class="empty-state"><strong class="red">分析失败</strong><p>${escapeHtml(error.message)}</p></div>`;
  }
}

function renderAnalysisResult(result) {
  const p = result.primary, plan = p.plan;
  const quote = result.realtime_quote;
  const action = result.opportunity ? (plan?.direction === 'long' ? '做多候选' : '做空候选') : '暂不进场';
  $('#analysisResult').innerHTML = `<div class="analysis-summary"><div class="analysis-verdict"><span>${result.symbol} ${escapeHtml(result.name)}</span><strong class="${result.opportunity ? 'positive' : ''}">${action}</strong><p>首选 ${escapeHtml(p.title)} · ${p.score}/100</p>${quote?.quote_available ? `<div class="signal-live"><span>实时快照</span><strong class="${signClass(quote.pct_change)}">${price(quote.price)} · ${signed(quote.pct_change,2)}%</strong><span>成交额 ${compactAmount(quote.amount)}</span><small>${clockTime(quote.last_trade_time)}</small></div>` : ''}${plan ? `<div class="signal-plan"><div><small>买入触发价</small><strong>${price(plan.entry)}</strong></div><div><small>保护价</small><strong class="red">${price(plan.stop)}</strong></div><div><small>第一盈利目标</small><strong>${price(plan.target1)}</strong></div><div><small>第二盈利目标</small><strong>${price(plan.target2)}</strong></div></div>` : ''}</div><div class="analysis-details"><strong>为什么这样判断</strong><ul>${(result.explanation || []).map(item => `<li>${escapeHtml(plainLanguage(item))}</li>`).join('')}</ul>${p.blockers?.length ? `<strong class="red">暂时不能买的原因</strong><ul>${p.blockers.map(item => `<li>${escapeHtml(plainLanguage(item))}</li>`).join('')}</ul>` : ''}</div></div>`;
}

async function getQuote() {
  const symbol = $('#orderSymbol').value.trim();
  if (!symbol) return toast('缺少股票代码', '先输入6位股票代码。', 'error');
  try {
    const quote = await api(`/api/quote?symbol=${encodeURIComponent(symbol)}`);
    $('#orderPrice').value = quote.price;
    state.quoteName = quote.name;
    updateEstimate();
    toast('已获取实时快照', `${quote.symbol} ${quote.name}：${price(quote.price)} · ${clockTime(quote.last_trade_time)}`, 'success');
  } catch (error) { toast('行情获取失败', error.message, 'error'); }
}

async function submitOrder(event) {
  event.preventDefault();
  if (!supportsDeferredOrders()) {
    return toast('请先重启看板', '当前后端仍会立即成交，已为你拦截本次委托。', 'error');
  }
  const side = $('input[name="side"]:checked').value;
  const body = {
    symbol: $('#orderSymbol').value.trim(), name: state.quoteName || null, side,
    price: Number($('#orderPrice').value), quantity: Number($('#orderQuantity').value),
    order_type: $('#orderType').value,
    stop_loss: optionalNumber('#orderStop'), target1: optionalNumber('#orderTarget1'), target2: optionalNumber('#orderTarget2'),
  };
  try {
    const result = await api('/api/orders', { method: 'POST', body: JSON.stringify(body) });
    const filled = result.status === 'FILLED';
    toast(filled ? '限价单已成交' : '模拟委托已创建', `${sideName(side)} ${body.symbol} ${body.quantity}股；${conditionRule(result)}。${filled ? '已按最新有效报价模拟成交。' : '非交易时段或条件未满足时继续等待。'}`, 'success');
    event.target.reset();
    $('#orderQuantity').value = 100;
    state.quoteName = '';
    updateOrderSide(); updateEstimate();
    await loadDashboard();
  } catch (error) { toast('模拟委托失败', error.message, 'error'); }
}

async function saveSettings(event) {
  event.preventDefault();
  const body = {
    risk_per_trade_pct: Number($('#settingRisk').value) / 100,
    max_position_pct: Number($('#settingPosition').value) / 100,
    max_positions: Number($('#settingMaxPositions').value),
    strict_switch_protection: $('#settingStrictSwitch').checked,
    chinext_enabled: $('#settingChinext').checked,
    star_market_enabled: $('#settingStarMarket').checked,
    commission_rate: Number($('#settingCommission').value) / 100,
    min_commission: Number($('#settingMinCommission').value),
    stamp_duty_rate: Number($('#settingStamp').value) / 100,
    slippage_bps: Number($('#settingSlippage').value),
    tp1_exit_pct: Number($('#settingTp1Exit').value) / 100,
    breakeven_trigger_r: Number($('#settingBreakevenR').value),
    hard_stop_loss_pct: Number($('#settingHardStopLoss').value),
    hard_stop_atr_multiple: Number($('#settingHardStopAtr').value),
    enforce_t1: $('#settingT1').checked,
  };
  try {
    const result = await api('/api/settings', { method: 'PUT', body: JSON.stringify(body) });
    state.dirtySettings.clear();
    toast(
      '设置已保存',
      result.scan_started || result.scan_queued
        ? '板块权限已生效，正在按新的权限股票池重新扫描。'
        : '新的模拟风控参数将在后续委托中生效。',
      'success',
    );
    await loadDashboard();
  }
  catch (error) { toast('保存失败', error.message, 'error'); }
}

async function saveSettingToggle(event) {
  const control = event.target;
  const mapping = {
    settingStrictSwitch: 'strict_switch_protection',
    settingChinext: 'chinext_enabled',
    settingStarMarket: 'star_market_enabled',
    settingT1: 'enforce_t1',
  };
  const key = mapping[control.id];
  if (!key || state.savingSettings.has(control.id)) return;
  state.savingSettings.add(control.id);
  control.disabled = true;
  try {
    const result = await api('/api/settings', {
      method: 'PUT',
      body: JSON.stringify({ [key]: control.checked }),
    });
    state.dirtySettings.delete(control.id);
    const poolChanged = (result.board_permissions_changed || []).length > 0;
    toast(
      '开关已保存',
      poolChanged
        ? `股票池权限已更新，${result.scan_queued ? '当前扫描结束后会自动重扫' : '已经开始按新股票池重扫'}。`
        : '远程和本地页面都会读取同一份已保存设置。',
      'success',
    );
  } catch (error) {
    state.dirtySettings.delete(control.id);
    toast('开关保存失败', error.message, 'error');
  } finally {
    state.savingSettings.delete(control.id);
    control.disabled = false;
    await loadDashboard(true);
  }
}

async function resetAccount() {
  if (state.resetAccount.saving) return;
  const input = $('#resetCash');
  const initialCash = Number(input.value);
  if (!Number.isFinite(initialCash) || initialCash < 10000) {
    toast('金额无效', '新的初始资金至少为10,000元。', 'error');
    input.focus();
    return;
  }
  state.resetAccount.saving = true;
  input.disabled = true;
  $('#confirmResetBtn').disabled = true;
  try {
    const result = await api('/api/account/reset', {
      method: 'POST',
      body: JSON.stringify({ initial_cash: initialCash }),
    });
    const savedCash = Number(result.account?.initial_cash);
    if (!Number.isFinite(savedCash) || Math.abs(savedCash - initialCash) > 0.005) {
      throw new Error(`服务器返回的初始资金与输入不一致：${savedCash || '未知'}`);
    }
    input.value = String(savedCash);
    if (state.data?.account) state.data.account = { ...state.data.account, ...result.account };
    $('#confirmModal').classList.remove('open');
    toast('模拟账户已重置', `初始资金已设为${money(savedCash)}；所有模拟交易数据已清空。`, 'success');
    while (state.loading) await new Promise(resolve => setTimeout(resolve, 25));
    await loadDashboard(true);
    state.resetAccount.dirty = false;
  } catch (error) {
    state.resetAccount.dirty = true;
    toast('重置失败', error.message, 'error');
  } finally {
    state.resetAccount.saving = false;
    input.disabled = false;
    $('#confirmResetBtn').disabled = false;
  }
}

async function handleDelegatedClick(event) {
  const strategy = event.target.closest('[data-strategy-key]');
  if (strategy && !strategy.disabled) {
    const item = (state.data.strategy_control?.strategies || []).find(value => value.key === strategy.dataset.strategyKey);
    if (!confirm(`确认切换到“${item?.label || strategy.dataset.strategyKey}”？旧自动挂单会撤销；严格组合还会在下一可交易日清理旧策略自动仓，手动仓不受影响。`)) return;
    try {
      const result = await api('/api/strategy', { method: 'POST', body: JSON.stringify({ key: strategy.dataset.strategyKey }) });
      toast('策略已切换', `当前运行${result.active_label}；撤销旧策略挂单 ${result.cancelled_orders} 笔，请重新扫描。`, 'success');
      await loadDashboard();
    } catch (error) { toast('策略切换失败', error.message, 'error'); }
    return;
  }
  const cancel = event.target.closest('[data-cancel-order]');
  if (cancel) {
    try { await api(`/api/orders/${cancel.dataset.cancelOrder}/cancel`, { method: 'POST', body: '{}' }); toast('撤单成功', '模拟条件单已撤销。', 'success'); await loadDashboard(); }
    catch (error) { toast('撤单失败', error.message, 'error'); }
    return;
  }
  const close = event.target.closest('[data-close-position]');
  if (close) {
    if (!supportsDeferredOrders()) return toast('请先重启看板', '当前后端仍会立即平仓，已拦截本次操作。', 'error');
    if (!confirm(`确认按服务器最新实时快照价为 ${close.dataset.closePosition} 创建卖出挂单？不会立即成交。`)) return;
    try { const result = await api(`/api/positions/${close.dataset.closePosition}/close`, { method: 'POST', body: '{}' }); toast('卖出挂单已创建', `${close.dataset.closePosition} ${conditionRule(result)}；仅在开盘交易时段检查。`, 'success'); await loadDashboard(); }
    catch (error) { toast('平仓失败', error.message, 'error'); }
    return;
  }
  const analyze = event.target.closest('[data-analyze-symbol]');
  if (analyze) {
    switchView('radar'); $('#analyzeSymbol').value = analyze.dataset.analyzeSymbol; $('#analyzeForm').requestSubmit();
  }
}

function updateOrderSide() {
  const side = $('input[name="side"]:checked').value;
  const orderType = $('#orderType').value;
  const button = $('#submitOrderBtn');
  button.textContent = `提交${side === 'BUY' ? '买入' : '卖出'}${orderType === 'LIMIT' ? '限价单' : '条件单'}`;
  button.classList.toggle('sell', side === 'SELL');
  $('#orderModeBadge').textContent = orderType === 'LIMIT' ? '普通限价' : '价格条件';
  $('#orderPriceLabel').textContent = orderType === 'LIMIT' ? '限价' : '触发价格';
  const hints = {
    LIMIT: side === 'BUY' ? '买入限价高于或等于现价时，可在交易时段立即成交。' : '卖出限价低于或等于现价时，可在交易时段立即成交。',
    CONDITION_UP: '只有最新价格涨到或高于触发价才成交。',
    CONDITION_DOWN: '只有最新价格跌到或低于触发价才成交。',
  };
  $('#orderTypeHint').textContent = hints[orderType];
}

function updateEstimate() {
  setText('#orderEstimate', money(Number($('#orderPrice').value || 0) * Number($('#orderQuantity').value || 0)));
}

function drawLineChart(canvas, points, color, referenceValue = null) {
  if (!canvas || canvas.offsetWidth === 0) return;
  const { ctx, width, height, dpr } = prepareCanvas(canvas);
  ctx.clearRect(0, 0, width, height);
  const pad = { l: 58*dpr, r: 18*dpr, t: 18*dpr, b: 34*dpr };
  const plotW = width - pad.l - pad.r, plotH = height - pad.t - pad.b;
  const chartPoints = points.length ? points : [{ equity: 0, recorded_at: null, _time: 0 }];
  const values = chartPoints.map(item => Number(item.equity));
  let min = Math.min(...values), max = Math.max(...values);
  if (Number.isFinite(referenceValue) && referenceValue > 0) { min = Math.min(min, referenceValue); max = Math.max(max, referenceValue); }
  if (max === min) { const spread = Math.max(1, Math.abs(max)*.015); max += spread; min -= spread; }
  ctx.font = `${11*dpr}px system-ui`; ctx.fillStyle = '#9aa1b1'; ctx.strokeStyle = '#eceef4'; ctx.lineWidth = dpr;
  for (let i=0;i<5;i++) {
    const y = pad.t + plotH*i/4;
    ctx.beginPath(); ctx.moveTo(pad.l,y); ctx.lineTo(width-pad.r,y); ctx.stroke();
    ctx.fillText(compactMoney(max-(max-min)*i/4), 2*dpr, y+3*dpr);
  }
  if (Number.isFinite(referenceValue) && referenceValue >= min && referenceValue <= max) {
    const referenceY = pad.t + (max-referenceValue)/(max-min)*plotH;
    ctx.save(); ctx.setLineDash([5*dpr,5*dpr]); ctx.strokeStyle='#b8bdc9';
    ctx.beginPath(); ctx.moveTo(pad.l,referenceY); ctx.lineTo(width-pad.r,referenceY); ctx.stroke(); ctx.restore();
  }
  const times = chartPoints.map((item, index) => Number.isFinite(item._time) ? item._time : new Date(item.recorded_at).getTime() || index);
  const coords = values.map((value,index) => ({
    // Valid trading minutes share the horizontal space evenly. Overnight and
    // lunch gaps are represented by a break, not by a long fake price move.
    x: pad.l + (values.length === 1 ? plotW/2 : plotW*index/(values.length-1)),
    y: pad.t + (max-value)/(max-min)*plotH,
  }));
  const segments=[];
  let segment=[];
  coords.forEach((point,index)=>{
    const gap=index > 0 ? times[index]-times[index-1] : 0;
    if(segment.length && gap > 10*60*1000){segments.push(segment);segment=[];}
    segment.push(point);
  });
  if(segment.length)segments.push(segment);
  const gradient = ctx.createLinearGradient(0,pad.t,0,height-pad.b); gradient.addColorStop(0,'rgba(98,85,231,.20)'); gradient.addColorStop(1,'rgba(98,85,231,.015)');
  segments.forEach(points=>{
    if(points.length > 1){
      ctx.beginPath(); points.forEach((p,i)=>i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y)); ctx.lineTo(points.at(-1).x,height-pad.b); ctx.lineTo(points[0].x,height-pad.b); ctx.closePath(); ctx.fillStyle=gradient; ctx.fill();
      ctx.beginPath(); points.forEach((p,i)=>i?ctx.lineTo(p.x,p.y):ctx.moveTo(p.x,p.y)); ctx.strokeStyle=color; ctx.lineWidth=2*dpr; ctx.stroke();
    }
  });
  if (coords.length) { const p=coords.at(-1); ctx.beginPath(); ctx.arc(p.x,p.y,3*dpr,0,Math.PI*2); ctx.fillStyle=color; ctx.fill(); ctx.strokeStyle='white'; ctx.lineWidth=2*dpr; ctx.stroke(); }
  if (chartPoints[0]?.recorded_at) {
    ctx.fillStyle='#9aa1b1'; ctx.font=`${10*dpr}px system-ui`;
    const labels = [chartPoints[0], chartPoints[Math.floor((chartPoints.length-1)/2)], chartPoints.at(-1)];
    labels.forEach((item,index) => {
      ctx.textAlign = index === 0 ? 'left' : index === 2 ? 'right' : 'center';
      const x = index === 0 ? pad.l : index === 2 ? width-pad.r : pad.l+plotW/2;
      ctx.fillText(chartTimeLabel(item.recorded_at, chartPoints.length > 2 && index === 0), x, height-8*dpr);
    });
    ctx.textAlign='left';
  }
  canvas._equityChartMeta = { points: chartPoints, coords: coords.map(item => ({ x:item.x/dpr, y:item.y/dpr })) };
}

function bindEquityChartHover(canvas, tooltip) {
  if (!canvas || !tooltip) return;
  canvas.addEventListener('mousemove', event => {
    const meta = canvas._equityChartMeta;
    if (!meta?.coords?.length || !meta.points[0]?.recorded_at) return;
    const canvasRect = canvas.getBoundingClientRect();
    const wrapRect = canvas.parentElement.getBoundingClientRect();
    const pointerX = event.clientX-canvasRect.left;
    let nearest = 0;
    meta.coords.forEach((point,index) => {
      if (Math.abs(point.x-pointerX) < Math.abs(meta.coords[nearest].x-pointerX)) nearest=index;
    });
    const item = meta.points[nearest];
    const initialCash = Number(state.data?.account?.initial_cash || 0);
    const change = initialCash > 0 ? (Number(item.equity)/initialCash-1)*100 : 0;
    tooltip.innerHTML = `<span>${escapeHtml(chartTimestamp(item.recorded_at))}</span><strong>${money(item.equity)}</strong><span class="${signClass(change)}">相对初始资金 ${change>=0?'+':''}${num(change,2)}%</span>`;
    tooltip.style.display='block';
    const localX=event.clientX-wrapRect.left, localY=event.clientY-wrapRect.top;
    const left=Math.max(7,Math.min(wrapRect.width-tooltip.offsetWidth-7,localX+13));
    const top=Math.max(7,Math.min(wrapRect.height-tooltip.offsetHeight-7,localY-tooltip.offsetHeight-9));
    tooltip.style.left=`${left}px`; tooltip.style.top=`${top}px`;
  });
  canvas.addEventListener('mouseleave', () => { tooltip.style.display='none'; });
}

function chartTimeLabel(value, includeDate=false) {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value).slice(5,16);
  const time = date.toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit',hour12:false});
  return includeDate ? `${date.getMonth()+1}-${String(date.getDate()).padStart(2,'0')} ${time}` : time;
}

function chartTimestamp(value) {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return String(value || '—');
  return date.toLocaleString('zh-CN',{month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',second:'2-digit',hour12:false});
}

function drawBarChart(canvas, values) {
  if (!canvas || canvas.offsetWidth === 0) return;
  const { ctx, width, height, dpr } = prepareCanvas(canvas); ctx.clearRect(0,0,width,height);
  const pad={l:45*dpr,r:12*dpr,t:18*dpr,b:27*dpr}, plotW=width-pad.l-pad.r, plotH=height-pad.t-pad.b;
  if (!values.length) { ctx.fillStyle='#a5aab7'; ctx.font=`${12*dpr}px system-ui`; ctx.textAlign='center'; ctx.fillText('产生卖出成交后显示逐笔盈亏',width/2,height/2); return; }
  const maxAbs=Math.max(1,...values.map(Math.abs)), zero=pad.t+plotH/2; ctx.strokeStyle='#dfe2ea'; ctx.beginPath(); ctx.moveTo(pad.l,zero);ctx.lineTo(width-pad.r,zero);ctx.stroke();
  const gap=4*dpr, barW=Math.max(3*dpr,(plotW-gap*(values.length-1))/values.length);
  values.forEach((v,i)=>{ const h=Math.abs(v)/maxAbs*plotH*.43, x=pad.l+i*(barW+gap), y=v>=0?zero-h:zero; ctx.fillStyle=v>=0?'#0ab58b':'#ef5267'; roundRect(ctx,x,y,barW,h,2*dpr); ctx.fill(); });
}

function prepareCanvas(canvas) {
  const dpr = Math.min(2, window.devicePixelRatio || 1), width=Math.max(10,canvas.clientWidth)*dpr, height=Math.max(10,canvas.clientHeight)*dpr;
  if (canvas.width !== width || canvas.height !== height) { canvas.width=width;canvas.height=height; }
  return { ctx: canvas.getContext('2d'), width, height, dpr };
}
function roundRect(ctx,x,y,w,h,r){ if(h<1)return;ctx.beginPath();ctx.roundRect?ctx.roundRect(x,y,w,h,r):ctx.rect(x,y,w,h); }

function stockCell(item) { return `<div class="stock-cell"><div class="stock-logo">${String(item.symbol).slice(-2)}</div><div><strong>${escapeHtml(item.name || item.symbol)}</strong><small>${escapeHtml(item.symbol)}</small></div></div>`; }
function emptyRow(cols, text) { return `<tr class="empty-row"><td colspan="${cols}">${text}</td></tr>`; }
function emptyBox(text) { return `<div class="empty-state"><strong>${text}</strong></div>`; }
function setText(selector, value) { const node=$(selector); if(node) node.textContent=value; }
function setPnl(selector, value, prominent=false) { const node=$(selector); node.textContent=signedMoney(value); node.className=signClass(value)+(prominent?' metric-value':''); }
function signClass(value) { return Number(value)>0?'positive':Number(value)<0?'negative':''; }
function money(value) { return new Intl.NumberFormat('zh-CN',{style:'currency',currency:'CNY',minimumFractionDigits:2}).format(Number(value||0)); }
function signedMoney(value) { const n=Number(value||0); return `${n>0?'+':''}${money(n)}`; }
function compactMoney(value) { const n=Number(value||0); return Math.abs(n)>=10000?`¥${num(n/10000,1)}万`:`¥${num(n,0)}`; }
function num(value,digits=2){ return Number(value||0).toLocaleString('zh-CN',{minimumFractionDigits:digits,maximumFractionDigits:digits}); }
function signed(value,digits=2){ const n=Number(value||0);return `${n>0?'+':''}${num(n,digits)}`; }
function price(value){ return value==null?'—':num(value,2); }
function costPrice(value){ return value==null?'—':num(value,3); }
function optionalPrice(value){ return value?price(value):'—'; }
function livePriceCell(item){ return `<div class="quote-price"><strong>${price(item.last_price)}</strong><small>${item.quote_available ? `${state.data?.realtime?.market_status === 'trading' ? '实时' : '快照'} ${clockTime(item.quote_time)}` : '缓存日K价'}</small></div>`; }
function clockTime(value){ return value ? String(value).slice(11,19) : '—'; }
function compactVolume(value){ const n=Number(value||0); return n>=10000?`${num(n/10000,2)}万手`:`${num(n,0)}手`; }
function compactAmount(value){ const n=Number(value||0); return n>=100000000?`${num(n/100000000,2)}亿`:n>=10000?`${num(n/10000,1)}万`:num(n,0); }
function profitFactor(value){ if(value==null)return '—';if(Number(value)>=999)return '∞';return num(value,2); }
function sideName(side){ return side==='BUY'?'买入':'卖出'; }
function statusName(status){ return ({NEW:'新建',PENDING:'待触发',FILLED:'已成交',CANCELLED:'已撤销',REJECTED:'已拒绝'})[status]||status; }
function orderTypeName(type){ return ({MARKET:'下次开盘执行',STOP:'策略条件单',LIMIT:'普通限价单',CONDITION_UP:'上涨触发条件单',CONDITION_DOWN:'下跌触发条件单'})[type]||type; }
function sourceName(source){ return ({MANUAL:'手动',AUTO_SIGNAL:'规则信号',RISK_ENGINE:'风控退出',ROUTE_EXIT:'策略切换退出'})[source]||source; }
function supportsDeferredOrders(){
  return Boolean(
    state.data?.capabilities?.deferred_order_matching &&
    state.data?.capabilities?.explicit_manual_order_types &&
    state.data?.capabilities?.t1_submit_validation
  );
}
function conditionRule(order){
  const trigger=price(order.trigger_price ?? order.requested_price);
  if(order.order_type==='MARKET')return `下次开盘报价触发（参考 ${trigger}）`;
  if(order.order_type==='LIMIT')return `普通限价${order.side==='BUY'?'买入':'卖出'} ${trigger}`;
  if(order.order_type==='CONDITION_UP')return `涨到或高于 ${trigger}`;
  if(order.order_type==='CONDITION_DOWN')return `跌到或低于 ${trigger}`;
  if(order.side==='BUY')return `涨到或高于 ${trigger}`;
  return `跌到或低于 ${trigger}`;
}
function strategyName(key){
  if(!key)return '手动';
  const item=(state.data?.strategy_control?.strategies||[]).find(strategy=>strategy.key===key);
  return item?.label||({trend_pullback:'趋势回调',range_rotation_sentiment:'横盘轮动',leader_breakout_sentiment:'快速突破',small_cap_reversal:'小市值反转',crowding_momentum:'抱团龙头'})[key]||key;
}
function plainLanguage(value){
  return String(value??'')
    .replace(/EMA(\d+)/gi,'近$1根K线加权平均价格')
    .replace(/MA(\d+)/gi,'近$1根K线平均价格')
    .replace(/ATR/gi,'平均波动幅度')
    .replace(/TP1/gi,'第一盈利目标')
    .replace(/TP2/gi,'第二盈利目标')
    .replace(/PF\b/gi,'赚亏金额比')
    .replace(/(\d+(?:\.\d+)?)R\b/g,'$1倍初始风险')
    .replace(/volume_dynamic/gi,'价格方向与成交量互相确认')
    .replace(/barbwire/gi,'窄幅来回震荡')
    .replace(/原始分/g,'未经缩放的规则评分')
    .replace(/结构止损/g,'按近期低点设置的保护价')
    .replace(/量比/g,'当天成交量与近20日平均量之比')
    .replace(/最大回撤/g,'历史最大下跌')
    .replace(/Level-1/gi,'秒级行情快照')
    .replace(/\brange\b/gi,'横盘')
    .replace(/\bbull\b/gi,'牛市')
    .replace(/\bbear\b/gi,'熊市')
    .replace(/横截面/g,'同一时间的全市场排名')
    .replace(/周频/g,'每周一次')
    .replace(/市场宽度/g,'上涨股票覆盖面')
    .replace(/现金/g,'存在熊市风险');
}
function shortDate(value){ return String(value).replace('T',' ').slice(0,16); }
function formatTime(value){ return value?String(value).replace('T',' ').slice(0,19):'—'; }
function optionalNumber(selector){ const value=$(selector).value;return value===''?null:Number(value); }
function escapeHtml(value){ return String(value??'').replace(/[&<>'"]/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char])); }
function debounce(fn, wait){ let timer;return (...args)=>{clearTimeout(timer);timer=setTimeout(()=>fn(...args),wait);}; }
function toast(title,message,type='') { const node=document.createElement('div');node.className=`toast ${type}`;node.innerHTML=`<strong>${escapeHtml(title)}</strong><p>${escapeHtml(message)}</p>`;$('#toastStack').appendChild(node);setTimeout(()=>node.remove(),4800); }
