const state = {
  data: null,
  loading: false,
  mutationEpoch: 0,
  activeView: 'overview',
  quoteName: '',
  quoteSymbol: '',
  quoteReqSeq: 0,
  analyzeReqSeq: 0,
  dirtySettings: new Set(),
  savingSettings: new Set(),
  savingSettingsForm: false,
  savingAuto: false,
  savingStrategy: false,
  startingScan: false,
  submittingOrder: false,
  syncingSignals: false,
  closingPositions: new Set(),
  cancellingOrders: new Set(),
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
  let payload = null;
  try {
    payload = await response.json();
  } catch (_) {
    payload = null;
  }
  if (!response.ok) throw new Error(payload?.error || `请求失败 (${response.status})`);
  if (payload === null || typeof payload !== 'object') {
    throw new Error('服务器返回了无效的 JSON 数据');
  }
  return payload;
}

async function loadDashboard(showErrors = false) {
  if (state.loading) return false;
  state.loading = true;
  const reqEpoch = state.mutationEpoch;
  try {
    const nextData = await api('/api/dashboard');
    if (!nextData || !nextData.account || !nextData.engine || !nextData.settings) {
      throw new Error('服务器返回了不完整的看板数据');
    }
    if (reqEpoch !== state.mutationEpoch) return false;
    state.data = nextData;
    renderAll();
    return true;
  } catch (error) {
    if (showErrors) toast('连接失败', error.message, 'error');
    return false;
  } finally {
    state.loading = false;
  }
}

async function waitForDashboardRefresh() {
  while (state.loading) await new Promise(resolve => setTimeout(resolve, 25));
  return await loadDashboard(true);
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
    overview: ['账户总览', '资金盈亏、今日机会与风控状态一眼看清'],
    radar: ['市场雷达', '扫描全市场找次日机会，也能单股体检'],
    paper: ['交易中心', '查看资金、手动买卖与一键管持仓'],
    orders: ['订单与成交', '成交账单、挂单状态和系统运行记录'],
    analytics: ['绩效分析', '看看一共赚了多少、历史最大回落与熊市避险效果'],
    settings: ['策略与系统设置', '切换运行策略，调整仓位、板块权限和手续费'],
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
  $('#orderSymbol').addEventListener('input', () => {
    state.quoteReqSeq += 1;
    state.quoteName = '';
    state.quoteSymbol = '';
  });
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
  $('#strategyCard').title = `${Object.values(engine.strategy_stack || {}).join(' · ')} · 当前建议：${plainLanguage(strategyControl?.recommendation?.label || '暂无')}；${plainLanguage(strategyControl?.recommendation?.reason || '')}`;
  renderMarketRegime();
  renderRealtimeState();
  if (!state.savingAuto) {
    $('#autoToggle').checked = Boolean(account.auto_enabled);
  }
  $('#autoToggle').disabled = Boolean(state.savingAuto);
  $('#autoText').textContent = account.auto_enabled ? '运行中' : '已暂停';
  $('#autoText').className = account.auto_enabled ? 'positive' : '';
  $('#paperAutoBtn').textContent = account.auto_enabled ? '暂停自动开仓' : '启用自动交易';
  $('#paperAutoBtn').disabled = Boolean(state.savingAuto);
  const syncBtn = $('#syncSignalsBtn');
  const latestScan = state.data?.latest_scan || {};
  const scanStale = Boolean(latestScan.stale_strategy || latestScan.stale_permissions);
  if (syncBtn) {
    syncBtn.disabled = Boolean(state.syncingSignals) || scanStale;
  }
  const banner = $('#scanBanner');
  const bannerState = scanBannerState(status);
  banner.classList.toggle('running', Boolean(status.running));
  banner.classList.toggle('warning', bannerState.warning);
  $('#scanMessage').textContent = bannerState.title;
  $('#scanMeta').textContent = bannerState.message;
  const scanBusy = Boolean(status.running) || Boolean(state.startingScan);
  [$('#scanBtn'), $('#radarScanBtn')].forEach(button => {
    button.disabled = scanBusy;
    button.lastChild.textContent = scanBusy ? '扫描中' : button.id === 'scanBtn' ? '立即扫描' : '重新扫描';
  });
}

function scanBannerState(status) {
  const issues = (status.background_checks || []).filter(item => item.error);
  const symbolWarnings = (status.symbol_warnings || []).filter(Boolean);
  const failed = ['error', 'data_error'].includes(status.stage);
  const warning = failed || issues.length > 0 || symbolWarnings.length > 0 || status.stage === 'partial';
  let title = status.running ? '规则引擎正在工作' : '规则引擎已就绪';
  if (failed) title = status.stage === 'data_error' ? '行情获取异常 · 等待重试' : '扫描未完成';
  else if (issues.length) title = status.running ? '扫描中 · 部分检查异常' : '自动检查异常 · 等待重试';
  else if (symbolWarnings.length) title = status.running ? '扫描中 · 单标的撮合告警' : '单标的撮合告警（已隔离）';
  else if (status.stage === 'partial') title = '扫描完成 · 部分股票失败';
  const details = issues.map(item => `${item.name}：${item.error}${item.retry_at ? `（${item.retry_at.slice(11, 19)}后重试）` : ''}`);
  if (symbolWarnings.length) {
    const preview = symbolWarnings.slice(0, 3).join('；');
    const extra = symbolWarnings.length > 3 ? ` 等${symbolWarnings.length}项` : '';
    details.push(`单标的告警：${preview}${extra}`);
  }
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
  card.title = realtime.error || `${realtime.source || '腾讯主用 / 东方财富备用'} 行情快照`;
}

function computeBearCppiState(bearInfo) {
  const latest = bearInfo?.latest || {};
  const dd = Number(bearInfo?.current_drawdown_pct ?? latest.account_drawdown_pct ?? 0);
  const win = Number(bearInfo?.cppi_peak_window_sessions || 180);
  const sm = bearInfo?.cppi_smooth;
  let capPct = 85;
  if (sm && Number(sm.ceil_dd_pct || 0) > 0) {
    const maxCap = Number(sm.max_cap_pct ?? 85);
    const floorCap = Number(sm.floor_cap_pct ?? 15);
    const knee = Number(sm.knee_dd_pct ?? 3.5);
    const ceil = Number(sm.ceil_dd_pct ?? 10.0);
    if (dd <= knee) capPct = Math.round(maxCap);
    else if (dd >= ceil) capPct = Math.round(floorCap);
    else capPct = Math.round(maxCap - (maxCap - floorCap) * ((dd - knee) / Math.max(1e-6, ceil - knee)));
  } else if (latest.effective_total_cap_pct != null) {
    capPct = Math.round(Number(latest.effective_total_cap_pct) * 100);
  } else if (Array.isArray(bearInfo?.cppi_tiers) && bearInfo.cppi_tiers.length) {
    capPct = Math.round(Number(bearInfo.cppi_tiers[0].cap_pct ?? capPct));
    for (const tier of bearInfo.cppi_tiers) {
      if (dd >= Number(tier.drawdown_pct ?? 0)) capPct = Math.round(Number(tier.cap_pct ?? capPct));
    }
  } else {
    capPct = dd >= 10.0 ? 15 : dd <= 3.5 ? 85 : Math.round(85 - 70 * ((dd - 3.5) / 6.5));
  }
  return { capPct, dd, win, latest };
}

function parallelDragonLimit(dragonInfo) {
  const base = finiteNum(dragonInfo?.global_dragon_cap_pct, 20);
  return dragonInfo?.c03_reduced ? `${base / 2}%（C03 减半）` : `${base}%`;
}

function renderMarketRegime() {
  const regime = state.data?.market_regime || {};
  const engine = state.data?.engine || {};
  const control = state.data?.strategy_control || {};
  const automatic = Boolean(control.automatic_mode) || control.active_key === AUTOMATIC_STRATEGY_KEY;
  const isBearSleeve = engine.execution_strategy_key === 'bear_cash_sleeve';
  const pr = control.portfolio_router || {};
  const routerOverlay = pr.environment_overlay || pr.overlay || '';
  const isPureCashPause = automatic && engine.execution_strategy_key === 'cash' && ['fast_exhaustion_cash', 'fast_fade_cash'].includes(routerOverlay);
  const bearCppi = computeBearCppiState(engine.bear_cash_sleeve);
  const regimeState = ['bull', 'sideways', 'bear'].includes(regime.public_state) ? regime.public_state : 'unknown';
  const label = regime.public_label || '数据不足';
  const classes = ['regime-bull', 'regime-sideways', 'regime-bear', 'regime-normal', 'regime-transition', 'regime-systemic_bear', 'regime-unknown'];
  const card = $('#marketRegimeCard');
  classes.forEach(name => card.classList.remove(name));
  card.classList.add(`regime-${regimeState}`);
  card.title = plainLanguage(regime.public_reason || regime.reason || 'A500市场状态');
  setText('#marketRegimeText', label);
  const dateTag = regime.date ? String(regime.date).slice(5) : '日K';
  setText(
    '#marketRegimeMeta',
    isPureCashPause
      ? '大盘(A500) · 过热休息（空仓等待）'
      : isBearSleeve
        ? `大盘(A500) · 熊市避险（股票上限${bearCppi.capPct}%）`
        : regime.entry_ma_blocked
          ? `大盘(A500) · 低于20日线（趋势暂停）`
          : `大盘(A500) · ${dateTag}`
  );

  const badge = $('#riskStateBadge');
  classes.forEach(name => badge.classList.remove(name));
  badge.classList.add(`regime-${regimeState}`);
  badge.querySelector('b').textContent = label;
  setText('#riskMarketState', label);
  const bearInfo = engine.bear_cash_sleeve || {};
  const etfEnabled = Boolean(bearInfo.defensive_etf?.enabled);
  const heatHot = automatic && Boolean(bearInfo.heat_switch?.heat_hot || engine.dragon_ultrashort?.latest?.heat_hot);
  const dragonParallelTag = heatHot && !isBearSleeve && !isPureCashPause ? ` + 并行龙头基础上限${parallelDragonLimit(engine.dragon_ultrashort)}` : '';
  const c03Policy = engine.execution_strategy_key === 'small_cap_reversal'
    ? 'A500 低于 MA20 · 小市值反转（最多8只）'
    : 'A500 低于 MA20 · 趋势暂停新买';
  const policyText = !automatic
    ? `手动模式 · ${plainLanguage(control.active_label || strategyName(engine.execution_strategy_key))}`
    : isPureCashPause
      ? '市场过热或转弱 · 暂时空仓观望'
      : isBearSleeve
        ? (heatHot
          ? `熊市里短线转热 · 切人气龙头短线（股票上限 ${Math.round(bearCppi.capPct * 45 / 85)}%${etfEnabled ? '，余钱放国债/黄金ETF' : ''}）`
          : (etfEnabled
            ? `熊市避险模式 · 85%闲钱买国债+黄金ETF，大跌恐慌时抄底反弹（股票上限 ${bearCppi.capPct}%）`
            : `熊市避险模式 · 稳健大盘 + 恐慌抄底反弹（总上限 ${bearCppi.capPct}%）`))
        : engine.dragon_ultrashort?.c03_reduced
          ? c03Policy + dragonParallelTag
          : regimeState === 'bear'
            ? '大盘走熊 · 暂停买进攻股票'
            : regimeState === 'bull'
              ? `大盘偏强 · 主跑趋势回调${dragonParallelTag}`
              : regimeState === 'sideways'
                ? regime.transition_active
                  ? '刚走出熊市还在观察期 · 先用熊市避险'
                  : regime.entry_ma_blocked
                    ? `大盘低于20日线 · 切小市值超跌反弹（最多8只）${dragonParallelTag}`
                    : `大盘震荡 · 主跑趋势回调（只买上午达标股）${dragonParallelTag}`
                : '大盘数据未齐 · 暂停自动开新仓';
  setText('#riskMarketPolicy', policyText);
  $('#riskMarketState').className = regimeState === 'bull' ? 'positive' : regimeState === 'sideways' ? 'warning-text' : regimeState === 'bear' ? 'negative' : '';
}

function renderMetrics() {
  const a = state.data.account;
  const p = state.data.performance;
  const engine = state.data.engine || {};
  const control = state.data.strategy_control || {};
  const automatic = Boolean(control.automatic_mode) || control.active_key === AUTOMATIC_STRATEGY_KEY;
  const isBearSleeve = engine.execution_strategy_key === 'bear_cash_sleeve';
  const isTrend = engine.execution_strategy_key === 'trend_pullback';
  const isSmall = engine.execution_strategy_key === 'small_cap_reversal';
  const isDragonMode = engine.execution_strategy_key === 'dragon_ultrashort';
  const bearCppi = computeBearCppiState(engine.bear_cash_sleeve);
  const heatHot = automatic && Boolean(engine.bear_cash_sleeve?.heat_switch?.heat_hot || engine.dragon_ultrashort?.latest?.heat_hot);
  setText('#kpiEquity', money(a.equity));
  setText('#kpiEquitySub', `初始资金 ${money(a.initial_cash)}`);
  setPnl('#kpiPnl', a.total_pnl, true);
  const returnNode = $('#kpiReturn');
  returnNode.textContent = `收益率 ${signed(a.return_pct, 2)}%`;
  returnNode.className = signClass(a.return_pct);
  setText('#kpiDrawdown', `${num(p.max_drawdown_pct, 2)}%`);
  setText('#kpiProfitFactor', profitFactor(p.profit_factor));
  setText('#kpiWinRate', `${num(p.win_rate, 2)}%`);
  setText('#kpiWinLoss', `赚 ${p.wins} 笔 / 亏 ${p.losses} 笔`);
  setText('#kpiCash', money(a.cash));
  const sweepInfo = engine.idle_cash_sweep || {};
  const sweepTag = sweepInfo.enabled
    ? ` · 闲钱理财累计 ${signed(sweepInfo.total_earned || 0, 2)}元`
    : '';
  setText('#kpiCashRatio', `现金占比 ${num(p.cash_ratio, 1)}%${sweepTag}`);
  setText('#kpiPositions', a.position_count);
  setText('#kpiMarketValue', `持仓市值 ${money(a.market_value)}`);
  setText('#kpiPending', a.pending_order_count);
  setText('#riskPerTrade', `${num(state.data.settings.risk_per_trade_pct * 100, 2)}%`);
  const baseMaxPosPct = Number(state.data.settings.max_position_pct || 0.2) * 100;
  const pvol = engine.portfolio_vol_control || {};
  const pvolNode = $('#riskVolControl');
  if (pvolNode) {
    if (!automatic) {
      pvolNode.textContent = isBearSleeve
        ? `手动熊市模式 · 股票仓位上限 ${bearCppi.capPct}%`
        : '手动模式（不自动按波动缩仓）';
      pvolNode.className = '';
    } else if (isBearSleeve) {
      pvolNode.textContent = `熊市按回撤控仓（股票上限 ${bearCppi.capPct}%）`;
      pvolNode.className = bearCppi.capPct < 85 ? 'warning-text' : 'positive';
    } else if (pvol.plain_summary) {
      pvolNode.textContent = plainLanguage(pvol.plain_summary);
      pvolNode.className = pvol.status === 'scaled_down' ? 'warning-text' : (pvol.status === 'calm' ? 'positive' : '');
    } else {
      pvolNode.textContent = '近20天走势平稳（按原定仓位买）';
      pvolNode.className = '';
    }
  }
  const volScaleTag = automatic && !isBearSleeve && pvol.status === 'scaled_down' && pvol.scale_pct != null
    ? ` · 波动偏大缩至${Math.round(Number(pvol.scale_pct))}%`
    : '';
  const etfDefEnabled = Boolean(engine.bear_cash_sleeve?.defensive_etf?.enabled);
  setText(
    '#riskMaxPosition',
    isBearSleeve
      ? (heatHot
        ? '单只最高20%（熊市短线龙头）'
        : (etfDefEnabled ? '85%闲钱配国债+黄金ETF / 抄底单只上限15%' : '18%（稳健大盘）/ 15%（恐慌抄底）'))
      : isTrend
        ? (automatic ? `主仓单只约15.4%（5只均分）· 龙头基础上限${parallelDragonLimit(engine.dragon_ultrashort)}${volScaleTag}` : '单只约19.2%（5只均分·手动）')
        : isSmall
          ? (automatic ? `主仓单只约9.5%（最多8只）· 龙头基础上限${parallelDragonLimit(engine.dragon_ultrashort)}${volScaleTag}` : '单只约11.9%（最多8只·手动）')
          : isDragonMode
            ? '单只最高25%（单跑龙头）'
            : `${num(baseMaxPosPct, 2)}%`
  );
  setText(
    '#riskMaxCount',
    isBearSleeve
      ? (heatHot
        ? (etfDefEnabled ? '龙头最多3只 + 缺钱时当天卖避险ETF腾钱' : '龙头最多3只（旧稳健股照常持有）')
        : (etfDefEnabled ? '2只避险ETF + 最多8只恐慌抄底股' : '最多8只（熊市防守）'))
      : isTrend
        ? (automatic ? '趋势最多5只 + 热盘龙头2只' : '趋势最多5只（手动）')
        : isSmall
          ? (automatic ? '小盘最多8只 + 热盘龙头2只' : '小盘最多8只（手动）')
          : isDragonMode
            ? '最多3只（留至少25%备用金）'
            : `${state.data.settings.max_positions}只`
  );
  const activityOverlay = engine.activity_position_overlay || {};
  let activityText;
  if (isBearSleeve) {
    activityText = heatHot
      ? `熊市短线龙头上限 ${Math.round(bearCppi.capPct * 45 / 85)}%（近半年最大回落 ${num(bearCppi.dd, 2)}%）`
      : (etfDefEnabled
        ? `85%闲钱放国债+黄金ETF避险，恐慌抄底股仓上限 ${bearCppi.capPct}%（近半年回落 ${num(bearCppi.dd, 2)}%）`
        : `按回落自动控仓（上限 ${bearCppi.capPct}% · 稳健大盘占25% · 近半年回落 ${num(bearCppi.dd, 2)}%）`);
  } else if (automatic && activityOverlay.enabled) {
    const coreText = isSmall
      ? '8成主仓（小盘最多8只，每只约9.5%）'
      : '8成主仓（趋势最多5只，每只约15.4%）';
    activityText = `${coreText} + 热盘龙头基础上限${parallelDragonLimit(engine.dragon_ultrashort)}${heatHot ? '（已启动）' : '（等短线转热）'}${volScaleTag}`;
  } else {
    activityText = '手动模式（按单策略均分或上限算仓）';
  }
  setText('#riskActivitySizing', activityText);
  const f8 = engine.open_sentiment_brake || {};
  const f8Latest = f8.latest || {};
  const f8Node = $('#riskOpenSentiment');
  if (f8Node) {
    if (!f8.enabled) {
      f8Node.textContent = '已关闭';
      f8Node.className = '';
    } else if (f8Latest.summary && f8Latest.status && f8Latest.status !== 'pending') {
      const datePrefix = f8Latest.trading_date ? `${String(f8Latest.trading_date).slice(5)} · ` : '';
      f8Node.textContent = `${datePrefix}${plainLanguage(f8Latest.summary)}`;
      f8Node.className = f8Latest.status === 'triggered' ? 'warning-text' : 'positive';
    } else {
      f8Node.textContent = '开盘前自动检测（最热7股高开不足3只就减仓，多数低开就减半）';
      f8Node.className = '';
    }
  }
  const usage = a.equity ? a.market_value / a.equity * 100 : 0;
  $('#riskUsage').textContent = `${num(usage, 0)}%`;
  $('#riskRing').style.background = `conic-gradient(var(--green) 0 ${Math.min(100, usage)}%,#edf0f5 ${Math.min(100, usage)}% 100%)`;
}

function renderAllocation() {
  const { account, positions } = state.data;
  setText('#donutEquity', compactMoney(account.equity));
  const colors = ['#6255e7', '#0ab58b', '#3b82f6', '#f4a42c', '#ef5267', '#8b7cf6', '#14b8a6'];
  const cashVal = Math.max(0, Number(account.cash || 0));
  const recvVal = Math.max(0, Number(account.dividend_receivable || 0));
  const sortedPos = [...(positions || [])]
    .map(item => ({ name: item.name || item.symbol, value: Math.max(0, Number(item.market_value || 0)) }))
    .filter(item => item.value > 0)
    .sort((a, b) => b.value - a.value);
  const parts = [{ name: '现金', value: cashVal }];
  if (recvVal > 0) {
    parts.push({ name: '应收红利', value: recvVal });
  }
  const topPos = sortedPos.slice(0, 4);
  parts.push(...topPos);
  const otherVal = sortedPos.slice(4).reduce((sum, item) => sum + item.value, 0);
  if (otherVal > 0) {
    parts.push({ name: `其他持仓(${sortedPos.length - 4}只)`, value: otherVal });
  }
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
  $('#allocationList').innerHTML = parts.map((part, index) => `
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
  const scanStale = Boolean(scan.stale_strategy || scan.stale_permissions);
  setText(
    '#scanTimeText',
    scan.stale_strategy
      ? `榜单属于${scan.strategy_label}，请重新扫描`
      : scan.stale_permissions
        ? '板块权限已变化，最新榜单需按新股票池重算'
        : scan.scanned_at
          ? `最近扫描 ${formatTime(scan.scanned_at)}`
          : '尚未扫描'
  );
  $('#syncSignalsBtn').disabled = scanStale || Boolean(state.syncingSignals);
  $('#topSignalPreview').innerHTML = opportunities.length ? opportunities.slice(0, 3).map((item, index) => {
    const a = item?.analysis || {}, primary = a.primary || {}, plan = primary.plan || {};
    const q = a.realtime_quote;
    const stopTag = primary.strategy === 'small_cap_reversal' ? '防接飞刀≥-1% · 周换池' : `止损 ${price(plan.stop)}`;
    return `<div class="preview-signal"><div><strong>${index + 1}. ${escapeHtml(a.name)}</strong><em>${escapeHtml(primary.score)}</em></div><p>${escapeHtml(a.symbol)} · ${q?.quote_available ? `实时 ${price(q.price)} (${signed(q.pct_change,2)}%)` : `计划入场 ${price(plan.entry)}`} · ${stopTag}</p></div>`;
  }).join('') : emptyBox('暂无合格机会');
  const metrics = [
    ['扫描时间', scan.scanned_at ? shortDate(scan.scanned_at) : '—'],
      ['权限内股票池', scan.universe_size || 0],
    ['成功读取日线', scan.analyzed || 0],
    ['前日成交不足', scan.liquidity_filtered || 0],
    ['全部合格', scan.confirmed || 0],
    ['耗时', scan.duration_seconds ? `${num(scan.duration_seconds / 60, 1)} 分钟` : '—'],
  ];
  $('#scanMetricCards').innerHTML = metrics.map(([label, value]) => `<article><small>${escapeHtml(label)}</small><strong>${escapeHtml(value)}</strong></article>`).join('');
}

function renderSignals() {
  const scan = state.data.latest_scan || {}, items = scan.opportunities || [];
  $('#signalGrid').innerHTML = scan.stale_strategy
    ? `<div class="empty-state"><span>↻</span><strong>需要按${escapeHtml(state.data.strategy_control?.active_label)}重新扫描</strong><p>旧榜单来自${escapeHtml(scan.strategy_label)}，系统不会把不同策略的候选混在一起。</p></div>`
    : scan.stale_permissions
      ? `<div class="empty-state"><span>↻</span><strong>板块权限已变化，正在按新股票池重算榜单</strong><p>旧榜单对应修改前的板块权限，请等待本次扫描完成或点击重新扫描后再同步信号。</p></div>`
      : items.length
        ? items.map((item, index) => signalCard(item, index)).join('')
        : `<div class="empty-state"><span>◎</span><strong>当前没有满足条件的机会</strong><p>规则不会为了凑满榜单数量而降低标准。</p></div>`;
}

function signalCard(item, index) {
  const a = item?.analysis || {}, p = a.primary || {}, plan = p.plan || {}, reasons = (p.reasons || []).slice(0, 3).map(plainLanguage).join('；');
  const sym = String(a.symbol ?? '');
  const quote = a.realtime_quote;
  const replaceTp2 = Boolean(state.data?.engine?.ma_trailing?.replace_tp2) && p.strategy === 'trend_pullback';
  const isBearSleeve = p.strategy === 'bear_cash_sleeve';
  const isBearCap = isBearSleeve && String(p.title || '').includes('冰点');
  const isDragon = p.strategy === 'dragon_ultrashort';
  const isDragonIce = isDragon && String(p.title || '').includes('冰点');
  const isSmallCap = p.strategy === 'small_cap_reversal';
  const capHoldDays = Number(state.data?.engine?.bear_cash_sleeve?.cap_hold_sessions || 3);
  const planHtml = isBearSleeve
    ? `<div class="signal-plan"><div><small>次日参考价</small><strong>${price(plan.entry)}</strong></div><div><small>-6%硬止损</small><strong class="red">${price(plan.stop)}</strong></div><div><small>退出方式</small><strong class="positive">${isBearCap ? `持满${capHoldDays}天开盘平仓` : '跌破20日线/两周换仓'}</strong></div><div><small>进场条件</small><strong class="positive">${isBearCap ? '09:35-10:30站稳均价' : '限开盘涨幅<9.5%'}</strong></div></div>`
    : isDragon
      ? `<div class="signal-plan"><div><small>参考价</small><strong>${price(plan.entry)}</strong></div><div><small>-7%硬止损</small><strong class="red">${price(plan.stop)}</strong></div><div><small>卖出规则</small><strong class="positive">封板继续拿 / 炸板按规则卖</strong></div><div><small>有效开盘区间</small><strong class="positive">${isDragonIce ? '[-1.5%,+5.0%]' : '[+0.5%,+4.5%]'}</strong></div></div>`
      : isSmallCap
        ? `<div class="signal-plan"><div><small>前收参考价</small><strong>${price(plan.entry)}</strong></div><div><small>防接飞刀条件</small><strong class="positive">站回≥-1% / ≤+5%</strong></div><div><small>放量滞涨止盈</small><strong class="positive">浮盈≥8%放量1.5倍卖</strong></div><div><small>换仓与数量</small><strong class="positive">每周换池 · 最多8只</strong></div></div>`
        : `<div class="signal-plan"><div><small>上午突破买点</small><strong>${price(plan.entry)}</strong></div><div><small>保护价(-9%封顶)</small><strong class="red">${price(plan.stop)}</strong></div><div><small>${p.strategy === 'trend_pullback' ? '第一目标(满仓抬保本)' : p.strategy === 'range_rotation_sentiment' ? '第一盈利目标(卖80%)' : p.strategy === 'leader_breakout_sentiment' ? '第一盈利目标(卖30%)' : '第一盈利目标'}</small><strong class="positive">${price(plan.target1)}</strong></div><div><small>${replaceTp2 ? '第二目标改为均线跟踪' : '第二盈利目标'}</small><strong class="positive">${replaceTp2 ? '14:45跌破5日均线' : price(plan.target2)}</strong></div></div>`;
  return `<article class="signal-card" data-rank="${index + 1}">
    <div class="signal-top"><div class="signal-name"><div class="stock-logo">${escapeHtml(sym.slice(-2))}</div><div><h3>${escapeHtml(a.name)}</h3><p>${escapeHtml(sym)} · ${escapeHtml(p.title)}</p></div></div><div class="score-ring">${escapeHtml(p.score)}</div></div>
    ${planHtml}
    ${quote?.quote_available ? `<div class="signal-live"><span>实时</span><strong class="${signClass(quote.pct_change)}">${price(quote.price)} · ${signed(quote.pct_change,2)}%</strong><span>量 ${compactVolume(quote.volume)} · 额 ${compactAmount(quote.amount)}</span><small>${escapeHtml(clockTime(quote.last_trade_time))}</small></div>` : ''}
    <p class="signal-reason">${escapeHtml(reasons || '全部规则条件通过')}。${isBearSleeve ? '按次日连续竞价开盘报价触发，超限自动放弃。' : '未触发不追价，出现失效条件则取消计划。'}</p>
    <div class="signal-foot"><span class="strategy-tag">${escapeHtml(strategyName(p.strategy))}</span><button data-analyze-symbol="${escapeHtml(sym)}">查看完整分析 →</button></div>
  </article>`;
}

function renderPositions() {
  const positions = state.data.positions || [];
  const rows = positions.map(positionRow).join('') || emptyRow(9, '暂无持仓');
  $('#overviewPositions').innerHTML = rows;
  $('#paperPositions').innerHTML = positions.map(paperPositionRow).join('') || emptyRow(10, '暂无持仓，可手动买入或同步策略信号');
}

function positionExitGuide(p) {
  const strat = p.strategy || '';
  const cost = Number(p.avg_cost || 0);
  if (strat === 'bear_cash_sleeve') {
    const sub = p.bear_sub_sleeve || 'slow_bull';
    const bear = state.data?.engine?.bear_cash_sleeve || {};
    if (sub === 'defensive_etf') {
      const etfInfo = bear.defensive_etf || {};
      const bandPct = Number(etfInfo.rebal_band_pct || 15);
      const weights = etfInfo.latest_plan?.weights || {};
      const wVal = weights[p.symbol];
      const wText = wVal != null ? `目标占比 ${num(Number(wVal) * 100, 1)}%` : '按稳健度自动配比';
      return {
        col1: `当天可买卖避险ETF · 不设股票止损<br><small>${wText} · 免印花税</small>`,
        col2: `比例偏差超${bandPct}%才调仓 · 换策略次日清<br><small>买股票缺钱时当天自动卖出变现</small>`,
        merged: `国债/黄金避险ETF（${wText}，不设股票硬止损）<br><small>偏差超${bandPct}%才调仓 · 买股缺钱当天自动变现 · 切回股票策略次日卖清</small>`,
      };
    }
    if (sub === 'capitulation') {
      const capTotal = Number(bear.cap_hold_sessions || 3);
      const held = Number(p.bear_hold_sessions || 0);
      const capTpPct = Number(bear.cap_take_profit_pct || 0);
      if (capTpPct > 0 && p.target1) {
        return {
          col1: `+${capTpPct}%盘中止盈 (${price(p.target1)})`,
          col2: `满${capTotal}日平仓<br><small>已持 ${held}/${capTotal} 日</small>`,
          merged: `盘中+${capTpPct}%止盈 (${price(p.target1)}) / 满${capTotal}日平<br><small>已持 ${held}/${capTotal} 日 · 切主策略清</small>`,
        };
      }
      return {
        col1: `不设上限封顶<br><small>让${capTotal}日反弹充分奔跑</small>`,
        col2: `满${capTotal}日开盘平仓<br><small>已持 ${held}/${capTotal} 日 · 切策略清</small>`,
        merged: `满${capTotal}日开盘平仓（已持 ${held}/${capTotal} 日）<br><small>-6%硬止损 · 不设固定止盈抢跑 · 切主策略清</small>`,
      };
    }
    const beTrigger = cost * 1.08;
    const beArmed = Boolean(p.breakeven_armed);
    const trailHigh = Number(p.bear_trail_high || 0);
    const trailActive = trailHigh >= cost * 1.12;
    const trailStop = trailActive ? trailHigh * 0.95 : null;
    const rebalTotal = Number(bear.slow_rebalance_sessions || 10);
    const rebalSessNum = parseStrictFinite(bear.rebalance_state?.sessions_since_rebal);
    const rebalText = Number.isFinite(rebalSessNum) && rebalSessNum < 900
      ? `双周换仓 ${rebalSessNum}/${rebalTotal}日`
      : `双周(${rebalTotal}日)换仓`;
    const ma20Ref = p.ma20_break_close_today || p.ma20_last_closed;
    const ma20Text = ma20Ref ? `收盘破20日均线 (${price(ma20Ref)})` : '收盘破20日均线';
    const col1 = trailActive
      ? `回撤5%锁利 ${price(trailStop)}`
      : beArmed
        ? `已保本 ${price(cost)}<br><small>+12%起回撤5%锁利</small>`
        : `+8%保本 ${price(beTrigger)}<br><small>+12%起回撤5%锁利</small>`;
    return {
      col1,
      col2: `${ma20Text}<br><small>${rebalText} · 切策略清</small>`,
      merged: `${trailActive ? `回撤5%锁利 ${price(trailStop)}` : (beArmed ? `已保本 ${price(cost)}` : `+8%保本`)} / ${ma20Text}<br><small>${rebalText} · +12%后回撤5%锁利</small>`,
    };
  }
  if (strat === 'dragon_ultrashort') {
    const dragonCfg = state.data?.engine?.dragon_ultrashort || {};
    const maxHold = Number(dragonCfg.max_hold_sessions || 3);
    const held = Number(p.dragon_hold_sessions || 0);
    return {
      col1: `封板继续拿 · 炸板卖<br><small>上午&lt;+6%或15分未回封 · 午后即卖</small>`,
      col2: `满${maxHold}天未板退出<br><small>弱市10:00/强市14:00 · 已持 ${held}/${maxHold} 天</small>`,
      merged: `封板继续拿 / 早午盘炸板退出<br><small>弱市10:00破均早撤 · 满${maxHold}天(弱10:00/强14:00) · 已持 ${held}/${maxHold} 天</small>`,
    };
  }
  if (strat === 'small_cap_reversal') {
    const gain8 = cost * 1.08;
    return {
      col1: `+8%起触发 (${price(gain8)})`,
      col2: `1.5倍放量滞涨<br><small>周五换池 · 切策略清</small>`,
      merged: `浮盈≥8%遇放量滞涨<br><small>${price(gain8)}起 · 周五换池</small>`,
    };
  }
  if (strat === 'crowding_momentum') {
    const hi = Math.max(cost, Number(p.highest_price || 0));
    const trail8 = hi * 0.92;
    return {
      col1: '不设上限',
      col2: `收盘破 ${price(trail8)} (-8%)<br><small>连3日出前50 · 抱团瓦解</small>`,
      merged: `高点回撤8% (${price(trail8)})<br><small>连3日出前50 · 抱团瓦解</small>`,
    };
  }
  if (strat === 'trend_pullback' && !p.target2) {
    const t1 = optionalPrice(p.target1);
    const trailActive = Boolean(p.trend_trail_active) && p.trend_trail_stop;
    const col2 = trailActive
      ? `锁利 ${price(p.trend_trail_stop)}<br><small>14:45破5日均线走</small>`
      : `14:45破5日均线<br><small>+25%启动回落15%锁利</small>`;
    return {
      col1: t1,
      col2,
      merged: `${t1} / ${trailActive ? `锁利 ${price(p.trend_trail_stop)}` : '14:45破5日均线'}`,
    };
  }
  const c1 = optionalPrice(p.target1);
  const c2 = optionalPrice(p.target2);
  return { col1: c1, col2: c2, merged: `${c1} / ${c2}` };
}

function positionRow(p) {
  const g = positionExitGuide(p);
  return `<tr><td>${stockCell(p)}</td><td>${finiteNum(p.quantity).toLocaleString()}股</td><td>${costPrice(p.avg_cost)}</td><td>${livePriceCell(p)}</td><td>${money(p.market_value)}</td><td class="${signClass(p.unrealized_pnl)}">${signedMoney(p.unrealized_pnl)}<br><small>${signed(p.pnl_pct,2)}%</small></td><td class="red">${optionalPrice(p.stop_loss)}</td><td>${g.merged}</td><td>${escapeHtml(strategyName(p.strategy))}</td></tr>`;
}

function paperPositionRow(p) {
  const available = finiteNum(p.available_sell_quantity ?? p.sellable_quantity ?? p.quantity);
  const sellable = finiteNum(p.sellable_quantity ?? p.quantity);
  const blocked = available <= 0;
  const t1Locked = Boolean(p.t1_locked) && sellable <= 0;
  const closing = state.closingPositions.has(String(p.symbol));
  const statusText = closing ? '平仓中...' : t1Locked ? 'T+1锁定' : blocked ? '已有卖单' : '平仓';
  const statusTitle = t1Locked ? 'T+1限制：今天没有可卖数量' : blocked ? '可卖数量已被其他卖单占用' : '';
  const g = positionExitGuide(p);
  return `<tr><td>${stockCell(p)}</td><td>${finiteNum(p.quantity).toLocaleString()}股<br><small class="${blocked ? 'red' : 'green'}">可卖 ${sellable.toLocaleString()}股 · 可新挂 ${available.toLocaleString()}股</small></td><td>${costPrice(p.avg_cost)}</td><td>${livePriceCell(p)}</td><td>${money(p.market_value)}</td><td class="${signClass(p.unrealized_pnl)}">${signedMoney(p.unrealized_pnl)}<br><small>${signed(p.pnl_pct,2)}%</small></td><td class="red">${optionalPrice(p.stop_loss)}</td><td>${g.col1}</td><td>${g.col2}</td><td><button class="mini-action danger" data-close-position="${escapeHtml(p.symbol)}" ${(blocked || closing) ? `disabled title="${escapeHtml(statusTitle)}"` : ''}>${escapeHtml(statusText)}</button></td></tr>`;
}

function renderOrders() {
  const orders = state.data.orders || [];
  const pending = orders.filter(order => ['NEW', 'PENDING'].includes(order.status));
  $('#pendingOrders').innerHTML = pending.map(order => {
    const cancelling = state.cancellingOrders.has(String(order.id));
    return `<tr><td>#${escapeHtml(order.id)}</td><td>${stockCell(order)}</td><td class="${order.side === 'BUY' ? 'positive' : 'negative'}">${sideName(order.side)}</td><td>${escapeHtml(sourceName(order.source))}</td><td>${finiteNum(order.quantity).toLocaleString()}股</td><td>${escapeHtml(conditionRule(order))}${order.quote_available ? `<br><small>当前 ${price(order.live_price)}</small>` : ''}${activityOrderText(order)}</td><td class="red">${optionalPrice(order.stop_loss)}</td><td>${optionalPrice(order.target1)} / ${optionalPrice(order.target2)}</td><td>${escapeHtml(order.signal_score ?? '—')}</td><td>${escapeHtml(formatTime(order.created_at))}</td><td><button class="mini-action danger" data-cancel-order="${escapeHtml(order.id)}" data-order-version="${escapeHtml(order.manual_order_version ?? 1)}" data-order-qty="${escapeHtml(order.quantity)}" data-order-updated-at="${escapeHtml(order.updated_at || '')}" ${cancelling ? 'disabled' : ''}>${cancelling ? '撤单中...' : '撤单'}</button></td></tr>`;
  }).join('') || emptyRow(11, '没有待触发订单');
  $('#orderHistory').innerHTML = orders.map(order => `<tr><td>#${escapeHtml(order.id)}</td><td>${escapeHtml(formatTime(order.created_at))}</td><td>${stockCell(order)}</td><td class="${order.side === 'BUY' ? 'positive' : 'negative'}">${sideName(order.side)}</td><td>${escapeHtml(orderTypeName(order.order_type))}</td><td>${finiteNum(order.quantity).toLocaleString()}</td><td>${price(order.trigger_price || order.requested_price)}</td><td><span class="status-pill status-${safeClassToken(order.status)}">${escapeHtml(statusName(order.status))}</span></td><td>${escapeHtml(sourceName(order.source))}</td><td>${escapeHtml(plainLanguage(order.message || '—'))}</td></tr>`).join('') || emptyRow(10, '暂无委托记录');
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
  const multTag = Math.abs(multiplier - 1) >= 0.005 ? ` · 仓位调至${Math.round(multiplier * 100)}%` : '';
  return `<br><small title="${escapeHtml(details.join(' · '))}">${escapeHtml(plainLanguage(order.activity_label))}${multTag}</small>`;
}

function renderTrades() {
  const trades = state.data.trades || [];
  $('#tradeHistory').innerHTML = trades.map(t => {
    const pnlCell = t.side === 'SELL'
      ? `${signedMoney(t.realized_pnl)}${t.pnl_pct_equity != null ? `<br><small>占总资产 ${signed(t.pnl_pct_equity, 2)}%</small>` : ''}`
      : '—';
    return `<tr><td>${escapeHtml(formatTime(t.traded_at))}</td><td>${stockCell(t)}</td><td class="${t.side === 'BUY' ? 'positive' : 'negative'}">${sideName(t.side)}</td><td>${price(t.price)}</td><td>${finiteNum(t.quantity).toLocaleString()}</td><td>${money(t.gross_amount)}</td><td>${money(t.commission)}</td><td>${money(t.stamp_duty)}</td><td class="${signClass(t.realized_pnl)}">${pnlCell}</td><td>${escapeHtml(plainLanguage(t.reason))}</td></tr>`;
  }).join('') || emptyRow(10, '暂无成交记录');
}

function renderEvents() {
  const events = state.data.events || [];
  $('#eventHistory').innerHTML = events.length ? events.map(event => `<div class="event-item ${safeClassToken(event.level)}"><span class="event-bullet"></span><div><strong>${escapeHtml(eventCategoryName(event.category))}</strong><p>${escapeHtml(plainLanguage(event.message))}</p></div><time>${escapeHtml(formatTime(event.created_at))}</time></div>`).join('') : `<div class="empty-state"><strong>暂无运行日志</strong></div>`;
}

function renderPaperAccount() {
  const a = state.data.account;
  setText('#paperInitialCash', money(a.initial_cash));
  setText('#paperEquity', money(a.equity));
  const ret = $('#paperReturn'); ret.textContent = `${signed(a.return_pct,2)}%`; ret.className = signClass(a.return_pct);
  const recv = Number(a.dividend_receivable || 0);
  setText('#paperCash', recv > 0 ? `${money(a.cash)} ｜ 应收红利 ${money(recv)}（另计入总权益）` : money(a.cash));
  setText('#paperMarketValue', money(a.market_value));
  setPnl('#paperRealized', a.realized_pnl);
  setPnl('#paperUnrealized', a.unrealized_pnl);
  const safeBackend = supportsDeferredOrders();
  $('#submitOrderBtn').disabled = !safeBackend || Boolean(state.submittingOrder);
  $('#submitOrderBtn').title = safeBackend ? '' : '后端仍是旧版本，请先重启看板';
}

function renderAnalytics() {
  const p = state.data.performance;
  setText('#analyticsTrades', p.closed_trades);
  setText('#analyticsAvgWin', money(p.average_win));
  setText('#analyticsAvgLoss', money(p.average_loss));
  setText('#analyticsPF', profitFactor(p.profit_factor));
  setText('#analyticsDD', `${num(p.max_drawdown_pct,2)}%`);

  const worstPct = Number(p.worst_trade_loss_pct_equity || 0);
  const worstNode = $('#analyticsWorstLossPct');
  if (worstNode) {
    worstNode.textContent = p.worst_trade_symbol ? `${signed(worstPct, 2)}%` : '0.00%';
    worstNode.className = worstPct < 0 ? 'negative' : '';
  }
  setText(
    '#analyticsWorstLossSub',
    p.worst_trade_symbol
      ? `${p.worst_trade_name || p.worst_trade_symbol}（${p.worst_trade_symbol}）· ${signedMoney(p.worst_trade_pnl)}`
      : '暂无亏损平仓'
  );
  setText(
    '#analyticsAvgPctPair',
    `${signed(Number(p.avg_loss_pct_equity || 0), 2)}% / ${signed(Number(p.avg_win_pct_equity || 0), 2)}%`
  );

  const bear = p.bear_sleeve_vs_cash || {};
  const bearDiffNode = $('#analyticsBearVsCash');
  const bearDdNode = $('#analyticsBearDD');
  if (bear.has_data) {
    const netPnl = Number(bear.net_pnl_vs_cash || 0);
    const netPct = Number(bear.net_return_vs_cash_pct || 0);
    if (bearDiffNode) {
      bearDiffNode.textContent = `${signedMoney(netPnl)} (${signed(netPct, 2)}%)`;
      bearDiffNode.className = signClass(netPnl);
    }
    setText(
      '#analyticsBearVsCashSub',
      `已平 ${signedMoney(bear.realized_pnl)} · 持仓浮盈 ${signedMoney(bear.unrealized_pnl)}（空仓基准 0%）`
    );
    if (bearDdNode) {
      bearDdNode.textContent = `${num(bear.active_max_drawdown_pct, 2)}%`;
      bearDdNode.className = Number(bear.active_max_drawdown_pct || 0) > 0 ? 'negative' : '';
    }
    setText(
      '#analyticsBearStatsSub',
      `已平 ${bear.closed_trades} 笔（胜率 ${num(bear.win_rate, 1)}%）· 持仓 ${bear.open_positions} 只 · 最差单笔 ${signed(bear.worst_trade_loss_pct_equity, 2)}%`
    );
  } else {
    if (bearDiffNode) { bearDiffNode.textContent = '暂无记录'; bearDiffNode.className = ''; }
    setText('#analyticsBearVsCashSub', '纯空仓同期基准 0.00%');
    if (bearDdNode) { bearDdNode.textContent = '—'; bearDdNode.className = ''; }
    setText('#analyticsBearStatsSub', '暂无熊市防御记录');
  }
}

function renderSettings() {
  if (!state.data?.settings) return;
  const s = state.data.settings;
  const value = (id, next) => {
    if (!state.savingSettingsForm && !state.dirtySettings.has(id) && !state.savingSettings.has(id)) $(`#${id}`).value = next;
  };
  const checked = (id, next) => {
    if (!state.savingSettingsForm && !state.dirtySettings.has(id) && !state.savingSettings.has(id)) $(`#${id}`).checked = Boolean(next);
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

function bearSleeveTelemetryHtml(bearInfo) {
  if (!bearInfo) return '';
  const { capPct, dd, win, latest } = computeBearCppiState(bearInfo);
  const defEtf = bearInfo.defensive_etf || {};
  const etfOn = Boolean(defEtf.enabled);
  const modeMap = {
    dual: '稳健大盘 + 恐慌抄底',
    slow_bull: '稳健慢涨大盘股（占熊市仓位25%）',
    capitulation: etfOn ? '恐慌大跌抄底（拿3天）+ 国债/黄金避险ETF' : '恐慌大跌抄底（拿3天）',
    defensive_etf: '国债+黄金避险ETF（511010 / 518880）',
    cash: etfOn ? '国债+黄金避险ETF（511010 / 518880）' : '暂无好机会，先空仓观望',
  };
  const modeLabel = modeMap[latest.active_mode] || (etfOn ? modeMap.defensive_etf : '等收盘后计算');
  const breadth = latest.market_breadth_ma20_pct != null ? `${num(latest.market_breadth_ma20_pct, 1)}%` : '—';
  const slowCnt = (latest.slow_bull_candidates || []).length;
  const capCnt = (latest.capitulation_candidates || []).length;
  const etfOpenCnt = Number(bearInfo.open_counts?.defensive_etf || Object.keys(defEtf.open_positions || {}).length || 0);
  const openTotal = Number(bearInfo.open_counts?.total || 0);
  const hs = bearInfo.heat_switch || {};
  const coldTarget = etfOn ? '继续拿着国债/黄金ETF避险' : '稳健大盘/恐慌抄底';
  const heatText = hs.as_of
    ? (hs.heat_hot
      ? `火热（昨涨停${hs.prev_limit_up_count}家 / 跌停${hs.prev_limit_down_count}家 / 最高${hs.prev_max_streak}连板 → 熊市切人气龙头短线）`
      : `偏冷（昨涨停${hs.prev_limit_up_count}家 / 跌停${hs.prev_limit_down_count}家 / 最高${hs.prev_max_streak}连板 → ${coldTarget}）`)
    : '等收盘检测（昨涨停≥45、跌停≤8且≥3连板才会切短线龙头）';
  let etfLine = '';
  if (etfOn) {
    const plan = defEtf.latest_plan || {};
    const weights = plan.weights || {};
    const etfLabel = code => ({ '511010': '国债ETF(511010)', '518880': '黄金ETF(518880)' })[code] || code;
    const wEntries = Object.entries(weights).map(([k, v]) => `${etfLabel(k)} ${num(Number(v) * 100, 1)}%`);
    const wTxt = wEntries.length ? wEntries.join(' / ') : (defEtf.symbols || ['511010', '518880']).map(etfLabel).join(' / ');
    etfLine = `<span><b>避险ETF配置</b> ${escapeHtml(wTxt)} · 已持 ${etfOpenCnt} 只（偏差不到${num(defEtf.rebal_band_pct || 15, 0)}%不折腾 · 当天可买卖免税）</span>`;
  }
  const countsText = etfOn
    ? `站上20日线股票占比 ${breadth} · 恐慌抄底备选 ${capCnt} 只 · 当前持仓 ${openTotal} 只`
    : `站上20日线股票占比 ${breadth} · 稳健大盘 ${slowCnt} / 恐慌抄底 ${capCnt} · 当前持仓 ${openTotal} 只`;
  return `<div class="bear-sleeve-telemetry"><span><b>熊市股票上限</b> ${capPct}%（按近半年回落 ${num(dd, 2)}% 自动调节）</span><span><b>当前子模式</b> ${escapeHtml(modeLabel)}</span><span><b>市场温度</b> ${escapeHtml(countsText)}</span>${etfLine}<span><b>短线热度</b> ${escapeHtml(heatText)}</span></div>`;
}

function dragonTelemetryHtml(dragonInfo, bearInfo) {
  if (!dragonInfo) return '';
  const latest = dragonInfo.latest || {};
  const hs = bearInfo?.heat_switch || {};
  const hot = Boolean(latest.heat_hot || hs.heat_hot);
  const lu = latest.prev_limit_up_count ?? hs.prev_limit_up_count;
  const ld = latest.prev_limit_down_count ?? hs.prev_limit_down_count;
  const st = latest.prev_max_streak ?? hs.prev_max_streak;
  const iceCnt = (latest.ice_candidates || []).length;
  const fyCnt = (latest.first_yin_candidates || []).length;
  const statusTxt = latest.as_of
    ? (hot ? `短线够热，已启动（昨涨停${lu}家 / 跌停${ld}家 / 最高${st}连板）` : `短线偏冷，暂不出手（昨涨停${lu}家 / 跌停${ld}家 / 最高${st}连板）`)
    : '等收盘检测（昨涨停≥45、跌停≤8且≥3连板才会启动）';
  return `<div class="bear-sleeve-telemetry"><span><b>短线热盘状态</b> ${escapeHtml(statusTxt)}</span><span><b>次日候补名单</b> 冰点转暖 ${iceCnt} 只 / 龙头回调 ${fyCnt} 只（最多选前 ${finiteNum(dragonInfo.max_candidates, 8)} 只）</span><span><b>资金配额</b> 并行龙头基础上限 ${parallelDragonLimit(dragonInfo)}（最多2只）· 熊市热盘最高4.5成（最多3只）</span><span><b>卖出纪律</b> 跌7%硬止损 · 封死涨停继续拿 · 炸板按时间卖 · 满3天没板走</span></div>`;
}

function renderStrategyControl() {
  const control = state.data.strategy_control || {}, recommendation = control.recommendation || {}, environment = state.data.strategy_environment || {};
  const router = control.portfolio_router || {};
  const bearInfo = state.data?.engine?.bear_cash_sleeve || null;
  const dragonInfo = state.data?.engine?.dragon_ultrashort || null;
  const automatic = Boolean(control.automatic_mode) || control.active_key === AUTOMATIC_STRATEGY_KEY;
  if (!state.savingStrategy) {
    $('#strategyAutoToggle').checked = automatic;
  }
  $('#strategyAutoToggle').disabled = Boolean(state.data.scan_status?.running) || Boolean(state.savingStrategy);
  setText('#strategyAutoText', automatic ? '自动总控接管' : '手动选择');
  const automaticStatus = router.status_label || state.data.engine.execution_strategy_label || '等待市场数据';
  setText('#strategyEnvironment', automatic ? `自动判断 · ${automaticStatus}` : `手动运行 · ${control.active_label || '未选择'}`);
  const box = $('#strategyRecommendation');
  box.classList.toggle('pause', !recommendation.key);
  box.classList.toggle('defensive', recommendation.key === 'bear_cash_sleeve');
  const recommendationTitle = plainLanguage(recommendation.title || (recommendation.key ? `总策略建议：${recommendation.label}` : (recommendation.label || '暂不推荐')));
  box.innerHTML = `<strong>${escapeHtml(recommendationTitle)}</strong><p>${escapeHtml(plainLanguage(recommendation.reason || '暂无可靠推荐理由'))}</p>`;
  const openDetails = new Set($$('#strategyCards .strategy-details[open]').map(el => el.dataset.key));
  const cards = (control.strategies || []).filter(item => item.key !== AUTOMATIC_STRATEGY_KEY).map(item => {
    const details = [...(item.entry_rules || []), ...(item.exit_rules || [])];
    const detailsHtml = details.length || item.evidence
      ? `<details class="strategy-details" data-key="${escapeHtml(item.key)}"${openDetails.has(item.key) ? ' open' : ''}><summary>查看规则要点</summary>${details.length ? `<ul>${details.map(rule => `<li>${escapeHtml(plainLanguage(rule))}</li>`).join('')}</ul>` : ''}${item.evidence ? `<div class="evidence">${escapeHtml(plainLanguage(item.evidence))}</div>` : ''}</details>`
      : '';
    const isBearHotDragon = item.key === 'dragon_ultrashort' && item.parallel_active && state.data?.engine?.execution_strategy_key === 'bear_cash_sleeve';
    const autoBadge = isBearHotDragon
      ? '<span class="auto-selected-badge">熊市热盘切换(最高45%)</span>'
      : item.parallel_active
        ? `<span class="auto-selected-badge">热盘同步运行 · 基础上限 ${parallelDragonLimit(dragonInfo)}</span>`
        : (item.auto_selected ? '<span class="auto-selected-badge">自动正在使用</span>' : '');
    return `<article class="strategy-choice ${item.active ? 'active' : ''} ${item.recommended ? 'recommended' : ''} ${item.component ? 'component-strategy' : ''} ${item.auto_selected ? 'auto-selected' : ''} ${item.key === 'bear_cash_sleeve' ? 'strategy-bear-sleeve' : ''}">
    <div class="strategy-choice-head"><h3>${escapeHtml(item.label)}</h3><div class="strategy-card-badges">${autoBadge}${item.recommended ? '<span class="recommended-badge">推荐</span>' : ''}</div></div><span class="environment">${escapeHtml(plainLanguage(item.environment))}</span><p>${escapeHtml(plainLanguage(item.summary))}</p>
    ${item.key === 'bear_cash_sleeve' ? bearSleeveTelemetryHtml(bearInfo) : ''}
    ${item.key === 'dragon_ultrashort' ? dragonTelemetryHtml(dragonInfo, bearInfo) : ''}
    ${detailsHtml}
    <button class="button ${item.active ? 'active-strategy' : 'secondary'}" data-strategy-key="${escapeHtml(item.key)}" ${(item.active || state.savingStrategy) ? 'disabled' : ''}>${item.active ? '当前手动运行' : '手动切换到此策略'}</button>
  </article>`;
  }).join('');
  $('#strategyCards').innerHTML = cards;
  const confirmationText = (router.confirmations || []).map(item => `${plainLanguage(item.label)}（${item.days}/${item.required_days}）`).join('；');
  const evaluationText = router.evaluation_date ? `判断数据日：${router.evaluation_date}` : '';
  setText('#strategySwitchNote', automatic ? [evaluationText, confirmationText ? `换挡倒计时：${confirmationText}` : '全天候自动协同：80% 主仓在趋势回调/小市值反转/熊市防守间自动切换，趋势和小市值模式下，热盘龙头基础上限 20%，A500 低于 MA20 时降至 10%（手动仓不受影响）'].filter(Boolean).join(' · ') : '手动模式：切换仅撤销旧未成交买单，已有持仓和止损保护不变。');
}

async function toggleAutomaticStrategy(event) {
  const enabled = event.target.checked;
  if (state.savingStrategy) {
    event.target.checked = !enabled;
    return;
  }
  if (enabled && !confirm('开启自动总控后，系统将按大盘强弱自动在趋势、小市值和熊市防守之间切换，趋势和小市值模式下，热盘龙头基础上限 20%，A500 低于 MA20 时降至 10%；旧挂单会撤销。确定开启？')) {
    event.target.checked = false;
    return;
  }
  state.savingStrategy = true;
  state.mutationEpoch += 1;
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
    state.mutationEpoch += 1;
    toast(enabled ? '自动已开启' : '已切回手动策略', enabled ? '自动规则已接管，并开始重新计算市场状态与运行策略。' : `已恢复手动运行${result.active_label}，并开始重新扫描。`, 'success');
    await waitForDashboardRefresh();
  } catch (error) {
    event.target.checked = !enabled;
    toast('自动策略切换失败', error.message, 'error');
    try { await waitForDashboardRefresh(); } catch (_) {}
  } finally {
    state.savingStrategy = false;
    if (state.data) renderStrategyControl();
    else event.target.disabled = Boolean(state.data?.scan_status?.running);
  }
}

function clearEquityChartCanvas(canvas, tooltip) {
  if (canvas) {
    if (canvas.offsetWidth > 0) {
      const { ctx, width, height } = prepareCanvas(canvas);
      ctx.clearRect(0, 0, width, height);
    }
    canvas._equityChartMeta = { points: [], coords: [] };
  }
  if (tooltip) tooltip.style.display = 'none';
}

function renderCharts() {
  if (!state.data) return;
  const curve = state.data.equity_curve || [];
  const windowed = equityChartWindow(curve);
  const showCurve = windowed.points.length > 0 && windowed.sourceEndIndex > 0;
  $('#equityEmpty').style.display = showCurve ? 'none' : 'grid';
  syncEquityChartControls(curve, windowed);
  const initialCash = finiteNum(state.data?.account?.initial_cash, 0);
  if (showCurve) {
    drawLineChart($('#equityChart'), windowed.points, '#6255e7', initialCash);
  } else if (windowed.points.length === 0) {
    drawLineChart($('#equityChart'), [], '#6255e7', initialCash);
    const tip = $('#equityTooltip');
    if (tip) tip.style.display = 'none';
  } else {
    clearEquityChartCanvas($('#equityChart'), $('#equityTooltip'));
  }
  drawLineChart($('#analyticsEquityChart'), windowed.points, '#6255e7', initialCash);
  const sells = (state.data.trades || []).filter(item => item.side === 'SELL').slice().reverse();
  drawBarChart($('#tradePnlChart'), sells.map(item => item.realized_pnl));
}

function equityChartWindow(curve) {
  const points = (curve || [])
    .map((item, index) => {
      const rawTime = item?.recorded_at;
      const validTimeStr = rawTime !== null && rawTime !== undefined && String(rawTime).trim() !== '';
      const parsedTime = validTimeStr ? new Date(rawTime).getTime() : NaN;
      return {
        ...item,
        _index: index,
        equity: parseStrictFinite(item?.equity),
        _time: parsedTime,
      };
    })
    .filter(item => Number.isFinite(item.equity) && Number.isFinite(item._time))
    .sort((a, b) => (a._time - b._time) || (a._index - b._index));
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
  } else if (state.equityView.range === '7d' || state.equityView.range === '30d') {
    const days = state.equityView.range === '7d' ? 7 : 30;
    const endDate = new Date(end._time);
    const windowStart = new Date(endDate.getFullYear(), endDate.getMonth(), endDate.getDate() - (days - 1)).getTime();
    startIndex = points.findIndex((item, index) => index <= requestedEnd && item._time >= windowStart);
    if (startIndex < 0) startIndex = requestedEnd;
  } else if (state.equityView.range !== 'all') {
    const duration = 60 * 60 * 1000;
    const threshold = end._time - duration;
    startIndex = points.findIndex((item, index) => index <= requestedEnd && item._time >= threshold);
    if (startIndex < 0) startIndex = requestedEnd;
  }
  let visible = points.slice(startIndex, requestedEnd + 1);
  if (visible.length === 1 && startIndex > 0) {
    const previous = points[startIndex - 1];
    const maxContextGap = 2 * 60 * 60 * 1000;
    if (state.equityView.range === 'all' || end._time - previous._time <= maxContextGap) visible = [previous, ...visible];
  }
  const first = visible[0] || end;
  const multiDay = new Date(first._time).toDateString() !== new Date(end._time).toDateString();
  const label = `${chartTimeLabel(first.recorded_at, true)} – ${chartTimeLabel(end.recorded_at, multiDay)} · ${visible.length} 个点`;
  return { points: visible, endIndex: requestedEnd, sourceEndIndex, label };
}

function syncEquityChartControls(curve, windowed) {
  $$('[data-equity-range] button').forEach(button => button.classList.toggle('active', button.dataset.range === state.equityView.range));
  ['#equityWindowLabel', '#analyticsEquityWindowLabel'].forEach(selector => setText(selector, windowed.label));
  ['#equityScroll', '#analyticsEquityScroll'].forEach(selector => {
    const input = $(selector);
    input.max = String(Math.max(0, windowed.sourceEndIndex));
    input.value = String(Math.max(0, windowed.endIndex));
    input.disabled = windowed.sourceEndIndex < 1 || state.equityView.range === 'all';
  });
  $$('[data-equity-latest]').forEach(button => { button.disabled = state.equityView.followLatest; });
}

async function startScan() {
  if (state.startingScan || state.data?.scan_status?.running) return;
  state.startingScan = true;
  state.mutationEpoch += 1;
  [$('#scanBtn'), $('#radarScanBtn')].forEach(button => {
    if (button) {
      button.disabled = true;
      if (button.lastChild) button.lastChild.textContent = '扫描中';
    }
  });
  try {
    const result = await api('/api/scan', { method: 'POST', body: JSON.stringify({}) });
    state.mutationEpoch += 1;
    toast(result.started ? '扫描已启动' : '扫描已经在运行', result.started ? '正在强制更新市场状态、运行策略并扫描权限内A股，页面会自动刷新进度。' : '不用重复点击，规则引擎没有偷懒。', 'success');
    await waitForDashboardRefresh();
  } catch (error) {
    toast('启动失败', error.message, 'error');
  } finally {
    state.startingScan = false;
    if (state.data) renderHeader();
    else {
      [$('#scanBtn'), $('#radarScanBtn')].forEach(button => {
        if (button) {
          button.disabled = false;
          if (button.lastChild) button.lastChild.textContent = button.id === 'scanBtn' ? '立即扫描' : '重新扫描';
        }
      });
    }
  }
}

async function syncSignals() {
  if (state.syncingSignals) return;
  state.syncingSignals = true;
  state.mutationEpoch += 1;
  const btn = $('#syncSignalsBtn');
  if (btn) btn.disabled = true;
  try {
    const result = await api('/api/signals/sync', { method: 'POST', body: '{}' });
    state.mutationEpoch += 1;
    toast('信号已同步', `新增 ${result.created} 笔条件单；重复持仓和超出风控的信号已跳过。`, 'success');
    await waitForDashboardRefresh();
  } catch (error) {
    toast('同步失败', error.message, 'error');
  } finally {
    state.syncingSignals = false;
    const latestScan = state.data?.latest_scan || {};
    if (btn) btn.disabled = Boolean(latestScan.stale_strategy || latestScan.stale_permissions);
  }
}

async function setAuto(enabled) {
  const toggle = $('#autoToggle');
  const paperBtn = $('#paperAutoBtn');
  if (state.savingAuto) return;
  state.savingAuto = true;
  state.mutationEpoch += 1;
  if (toggle) toggle.disabled = true;
  if (paperBtn) paperBtn.disabled = true;
  try {
    const result = await api('/api/auto', { method: 'POST', body: JSON.stringify({ enabled, resume_preview: enabled }) });
    state.mutationEpoch += 1;
    if (result.resuming) {
      if (toggle) toggle.checked = false;
      toast('已开始重新扫描', '本次名单仅供预览。完整扫描并成功提交后才会启用自动交易，扫描失败将保持暂停。');
      await waitForDashboardRefresh();
      return;
    }
    toast(enabled ? '自动交易已开启' : '自动开仓已暂停', enabled ? `已从最新榜单生成 ${result.created || 0} 笔挂单；盘中每10秒盯盘，收盘后自动重扫。` : '现有持仓与挂单都保留，暂停期间不会自动买新股，也不会自动调仓避险ETF（手里股票的止损与退出保护照常生效）。', 'success');
    await waitForDashboardRefresh();
  } catch (error) {
    if (toggle) toggle.checked = !enabled;
    toast('切换失败', error.message, 'error');
    try { await waitForDashboardRefresh(); } catch (_) {}
  } finally {
    state.savingAuto = false;
    if (state.data) renderHeader();
    else {
      if (toggle) toggle.disabled = false;
      if (paperBtn) paperBtn.disabled = false;
    }
  }
}

async function analyzeSymbol(event) {
  event.preventDefault();
  const symbol = $('#analyzeSymbol').value.trim();
  const timeframe = $('#analyzeTimeframe').value;
  const reqSeq = ++state.analyzeReqSeq;
  $('#analysisResult').innerHTML = `<div class="empty-state"><span class="scan-indicator"></span><strong>正在读取行情并运行规则</strong></div>`;
  try {
    const result = await api(`/api/analyze?symbol=${encodeURIComponent(symbol)}&timeframe=${encodeURIComponent(timeframe)}`);
    if (reqSeq !== state.analyzeReqSeq) return;
    renderAnalysisResult(result);
  } catch (error) {
    if (reqSeq !== state.analyzeReqSeq) return;
    $('#analysisResult').innerHTML = `<div class="empty-state"><strong class="red">分析失败</strong><p>${escapeHtml(error.message)}</p></div>`;
  }
}

function renderAnalysisResult(result) {
  const p = result?.primary || {}, plan = p.plan;
  const quote = result?.realtime_quote;
  const action = result?.opportunity ? (plan?.direction === 'long' ? '做多候选' : '做空候选') : '暂不进场';
  $('#analysisResult').innerHTML = `<div class="analysis-summary"><div class="analysis-verdict"><span>${escapeHtml(result?.symbol)} ${escapeHtml(result?.name)}</span><strong class="${result?.opportunity ? 'positive' : ''}">${action}</strong><p>首选 ${escapeHtml(p.title)} · ${escapeHtml(p.score)}/100</p>${quote?.quote_available ? `<div class="signal-live"><span>实时快照</span><strong class="${signClass(quote.pct_change)}">${price(quote.price)} · ${signed(quote.pct_change,2)}%</strong><span>成交额 ${compactAmount(quote.amount)}</span><small>${escapeHtml(clockTime(quote.last_trade_time))}</small></div>` : ''}${plan ? `<div class="signal-plan"><div><small>买入触发价</small><strong>${price(plan.entry)}</strong></div><div><small>保护价</small><strong class="red">${price(plan.stop)}</strong></div><div><small>第一盈利目标</small><strong>${price(plan.target1)}</strong></div><div><small>第二盈利目标</small><strong>${price(plan.target2)}</strong></div></div>` : ''}</div><div class="analysis-details"><strong>为什么这样判断</strong><ul>${(result?.explanation || []).map(item => `<li>${escapeHtml(plainLanguage(item))}</li>`).join('')}</ul>${p.blockers?.length ? `<strong class="red">暂时不能买的原因</strong><ul>${p.blockers.map(item => `<li>${escapeHtml(plainLanguage(item))}</li>`).join('')}</ul>` : ''}</div></div>`;
}

async function getQuote() {
  const symbol = $('#orderSymbol').value.trim();
  if (!symbol) return toast('缺少股票代码', '先输入6位股票代码。', 'error');
  const reqSeq = ++state.quoteReqSeq;
  try {
    const quote = await api(`/api/quote?symbol=${encodeURIComponent(symbol)}`);
    if (reqSeq !== state.quoteReqSeq || $('#orderSymbol').value.trim() !== symbol) return;
    $('#orderPrice').value = quote.price;
    state.quoteName = quote.name;
    state.quoteSymbol = symbol;
    updateEstimate();
    toast('已获取实时快照', `${quote.symbol} ${quote.name}：${price(quote.price)} · ${clockTime(quote.last_trade_time)}`, 'success');
  } catch (error) {
    if (reqSeq !== state.quoteReqSeq || $('#orderSymbol').value.trim() !== symbol) return;
    toast('行情获取失败', error.message, 'error');
  }
}

async function submitOrder(event) {
  event.preventDefault();
  if (state.submittingOrder) return;
  if (!supportsDeferredOrders()) {
    return toast('请先重启看板', '当前后端仍会立即成交，已为你拦截本次委托。', 'error');
  }
  state.submittingOrder = true;
  state.mutationEpoch += 1;
  const submitBtn = $('#submitOrderBtn');
  if (submitBtn) submitBtn.disabled = true;
  const side = $('input[name="side"]:checked').value;
  const symbolVal = $('#orderSymbol').value.trim();
  const body = {
    symbol: symbolVal,
    name: (state.quoteSymbol === symbolVal && state.quoteName) ? state.quoteName : null,
    side,
    price: Number($('#orderPrice').value), quantity: Number($('#orderQuantity').value),
    order_type: $('#orderType').value,
    stop_loss: optionalNumber('#orderStop'), target1: optionalNumber('#orderTarget1'), target2: optionalNumber('#orderTarget2'),
  };
  try {
    const result = await api('/api/orders', { method: 'POST', body: JSON.stringify(body) });
    state.mutationEpoch += 1;
    const st = String(result.status || '').toUpperCase();
    const filled = st === 'FILLED';
    const rejected = st === 'REJECTED' || st === 'CANCELLED';
    toast(
      filled ? '限价单已成交' : (rejected ? '委托未生效' : '委托已创建'),
      rejected
        ? `${sideName(side)} ${body.symbol}：${result.message || '委托已拒绝/撤销，请检查持仓与挂单。'}`
        : `${sideName(side)} ${body.symbol} ${body.quantity}股；${conditionRule(result)}。${filled ? '已按最新有效报价成交。' : '非交易时段或条件未满足时继续等待。'}`,
      rejected ? 'error' : 'success',
    );
    event.target.reset();
    $('#orderQuantity').value = 100;
    state.quoteReqSeq += 1;
    state.quoteName = '';
    state.quoteSymbol = '';
    updateOrderSide(); updateEstimate();
    await waitForDashboardRefresh();
  } catch (error) {
    toast('下单失败', error.message, 'error');
  } finally {
    state.submittingOrder = false;
    if (submitBtn) submitBtn.disabled = !supportsDeferredOrders();
  }
}

async function saveSettings(event) {
  event.preventDefault();
  if (state.savingSettingsForm || state.savingSettings.size > 0) return;
  const numericFields = [
    ['settingRisk', '单笔风险比例'],
    ['settingPosition', '单票仓位上限'],
    ['settingMaxPositions', '最大同时持仓'],
    ['settingCommission', '佣金率'],
    ['settingMinCommission', '最低佣金'],
    ['settingStamp', '卖出印花税'],
    ['settingSlippage', '成交滑点'],
    ['settingTp1Exit', '第一目标卖出比例'],
    ['settingBreakevenR', '手动单盈利保本倍数'],
    ['settingHardStopLoss', '最大亏损百分比'],
    ['settingHardStopAtr', '保护距离倍数'],
  ];
  const parsedNums = {};
  for (const [id, label] of numericFields) {
    const rawVal = $(`#${id}`)?.value;
    const parsed = parseStrictFinite(rawVal);
    if (!Number.isFinite(parsed)) {
      toast('参数无效', `${label}不能为空且必须为有效数字。`, 'error');
      $(`#${id}`)?.focus?.();
      return;
    }
    parsedNums[id] = parsed;
  }
  state.savingSettingsForm = true;
  state.mutationEpoch += 1;
  const submitBtn = $('#settingsForm button[type="submit"]');
  if (submitBtn) submitBtn.disabled = true;
  const toggleIds = ['settingStrictSwitch', 'settingChinext', 'settingStarMarket', 'settingT1'];
  toggleIds.forEach(id => {
    const el = $(`#${id}`);
    if (el) el.disabled = true;
  });
  const fieldSnapshots = {
    settingRisk: $('#settingRisk').value,
    settingPosition: $('#settingPosition').value,
    settingMaxPositions: $('#settingMaxPositions').value,
    settingStrictSwitch: $('#settingStrictSwitch').checked,
    settingChinext: $('#settingChinext').checked,
    settingStarMarket: $('#settingStarMarket').checked,
    settingCommission: $('#settingCommission').value,
    settingMinCommission: $('#settingMinCommission').value,
    settingStamp: $('#settingStamp').value,
    settingSlippage: $('#settingSlippage').value,
    settingTp1Exit: $('#settingTp1Exit').value,
    settingBreakevenR: $('#settingBreakevenR').value,
    settingHardStopLoss: $('#settingHardStopLoss').value,
    settingHardStopAtr: $('#settingHardStopAtr').value,
    settingT1: $('#settingT1').checked,
  };
  const body = {
    risk_per_trade_pct: parsedNums.settingRisk / 100,
    max_position_pct: parsedNums.settingPosition / 100,
    max_positions: parsedNums.settingMaxPositions,
    strict_switch_protection: fieldSnapshots.settingStrictSwitch,
    chinext_enabled: fieldSnapshots.settingChinext,
    star_market_enabled: fieldSnapshots.settingStarMarket,
    commission_rate: parsedNums.settingCommission / 100,
    min_commission: parsedNums.settingMinCommission,
    stamp_duty_rate: parsedNums.settingStamp / 100,
    slippage_bps: parsedNums.settingSlippage,
    tp1_exit_pct: parsedNums.settingTp1Exit / 100,
    breakeven_trigger_r: parsedNums.settingBreakevenR,
    hard_stop_loss_pct: parsedNums.settingHardStopLoss,
    hard_stop_atr_multiple: parsedNums.settingHardStopAtr,
    enforce_t1: fieldSnapshots.settingT1,
  };
  let savedOk = false;
  try {
    const result = await api('/api/settings', { method: 'PUT', body: JSON.stringify(body) });
    state.mutationEpoch += 1;
    savedOk = true;
    if (state.data?.settings) {
      Object.keys(body).forEach(k => {
        if (k in result) state.data.settings[k] = result[k];
      });
    }
    toast(
      '设置已保存',
      result.scan_started || result.scan_queued
        ? '板块权限已生效，正在按新的权限股票池重新扫描。'
        : '新参数将在后续委托中生效。',
      'success',
    );
    await waitForDashboardRefresh();
  } catch (error) {
    toast('保存失败', error.message, 'error');
  } finally {
    if (savedOk) {
      Object.entries(fieldSnapshots).forEach(([id, submittedVal]) => {
        const el = $(`#${id}`);
        if (!el) {
          state.dirtySettings.delete(id);
          return;
        }
        const currentVal = el.type === 'checkbox' ? el.checked : el.value;
        if (currentVal === submittedVal) {
          state.dirtySettings.delete(id);
        }
      });
    }
    state.savingSettingsForm = false;
    toggleIds.forEach(id => {
      const el = $(`#${id}`);
      if (el && !state.savingSettings.has(id)) el.disabled = false;
    });
    if (submitBtn) submitBtn.disabled = false;
    if (state.data) renderSettings();
  }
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
  if (!key || state.savingSettings.has(control.id) || state.savingSettingsForm) {
    if (state.savingSettingsForm && key) control.checked = !control.checked;
    return;
  }
  const desired = Boolean(control.checked);
  state.savingSettings.add(control.id);
  state.mutationEpoch += 1;
  control.disabled = true;
  try {
    const result = await api('/api/settings', {
      method: 'PUT',
      body: JSON.stringify({ [key]: desired }),
    });
    state.mutationEpoch += 1;
    if (state.data?.settings && key in result) {
      state.data.settings[key] = result[key];
    }
    const poolChanged = (result.board_permissions_changed || []).length > 0;
    toast(
      '开关已保存',
      poolChanged
        ? `股票池权限已更新，${result.scan_queued ? '当前扫描结束后会自动重扫' : '已经开始按新股票池重扫'}。`
        : '远程和本地页面都会读取同一份已保存设置。',
      'success',
    );
  } catch (error) {
    toast('开关保存失败', error.message, 'error');
  } finally {
    try {
      await waitForDashboardRefresh();
    } catch (_) {}
    state.dirtySettings.delete(control.id);
    state.savingSettings.delete(control.id);
    control.disabled = Boolean(state.savingSettingsForm);
    if (state.data) renderSettings();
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
  state.mutationEpoch += 1;
  input.disabled = true;
  $('#confirmResetBtn').disabled = true;
  try {
    const result = await api('/api/account/reset', {
      method: 'POST',
      body: JSON.stringify({ initial_cash: initialCash }),
    });
    state.mutationEpoch += 1;
    const savedCash = Number(result.account?.initial_cash);
    if (!Number.isFinite(savedCash) || Math.abs(savedCash - initialCash) > 0.005) {
      throw new Error(`服务器返回的初始资金与输入不一致：${savedCash || '未知'}`);
    }
    input.value = String(savedCash);
    if (state.data?.account) state.data.account = { ...state.data.account, ...result.account };
    state.equityView.followLatest = true;
    state.equityView.endIndex = null;
    $('#confirmModal').classList.remove('open');
    toast('账户已重置', `初始资金已设为${money(savedCash)}，历史记录已清空。`, 'success');
    await waitForDashboardRefresh();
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
  if (strategy && !strategy.disabled && !state.savingStrategy) {
    const item = (state.data.strategy_control?.strategies || []).find(value => value.key === strategy.dataset.strategyKey);
    if (!confirm(`确认手动切换到“${item?.label || strategy.dataset.strategyKey}”？旧未成交自动买单会撤销，已有持仓与止损保护保持不变。`)) return;
    state.savingStrategy = true;
    state.mutationEpoch += 1;
    strategy.disabled = true;
    try {
      const result = await api('/api/strategy', { method: 'POST', body: JSON.stringify({ key: strategy.dataset.strategyKey }) });
      state.mutationEpoch += 1;
      toast('策略已切换', `当前运行${result.active_label}；撤销旧策略挂单 ${result.cancelled_orders} 笔，请重新扫描。`, 'success');
      await waitForDashboardRefresh();
    } catch (error) {
      toast('策略切换失败', error.message, 'error');
    } finally {
      state.savingStrategy = false;
      renderStrategyControl();
    }
    return;
  }
  const cancel = event.target.closest('[data-cancel-order]');
  if (cancel && !cancel.disabled) {
    const oid = String(cancel.dataset.cancelOrder || '');
    if (!oid || state.cancellingOrders.has(oid)) return;
    const cancelPayload = {};
    if (cancel.dataset.orderVersion) cancelPayload.expected_version = Number(cancel.dataset.orderVersion);
    if (cancel.dataset.orderQty) cancelPayload.expected_quantity = Number(cancel.dataset.orderQty);
    if (cancel.dataset.orderUpdatedAt) cancelPayload.expected_updated_at = String(cancel.dataset.orderUpdatedAt);
    state.cancellingOrders.add(oid);
    state.mutationEpoch += 1;
    cancel.disabled = true;
    try {
      await api(`/api/orders/${oid}/cancel`, { method: 'POST', body: JSON.stringify(cancelPayload) });
      state.mutationEpoch += 1;
      toast('撤单成功', '挂单已撤销。', 'success');
      await waitForDashboardRefresh();
    } catch (error) {
      toast('撤单失败', error.message, 'error');
      await waitForDashboardRefresh();
    } finally {
      state.cancellingOrders.delete(oid);
      renderOrders();
    }
    return;
  }
  const close = event.target.closest('[data-close-position]');
  if (close && !close.disabled) {
    const sym = String(close.dataset.closePosition || '');
    if (!sym || state.closingPositions.has(sym)) return;
    if (!supportsDeferredOrders()) return toast('请先重启看板', '当前后端仍会立即平仓，已拦截本次操作。', 'error');
    if (!confirm(`确认按服务器最新实时快照价为 ${sym} 提交限价卖出平仓单？交易时段内若后续收到有效报价可能立即成交，若价格回落则挂单等待。`)) return;
    state.closingPositions.add(sym);
    state.mutationEpoch += 1;
    close.disabled = true;
    try {
      const result = await api(`/api/positions/${sym}/close`, { method: 'POST', body: '{}' });
      state.mutationEpoch += 1;
      const st = String(result.status || '').toUpperCase();
      const done = st === 'FILLED';
      const rejected = st === 'REJECTED' || st === 'CANCELLED';
      toast(
        done ? '平仓已成交' : (rejected ? '平仓未生效' : '卖出挂单已创建'),
        rejected
          ? `${sym}：${result.message || '平仓单已拒绝/撤销，持仓未变动。'}`
          : (done
            ? `${sym} 已按最新有效报价成交。`
            : `${sym} ${conditionRule(result)}；仅在开盘交易时段检查。`),
        rejected ? 'error' : 'success',
      );
      await waitForDashboardRefresh();
    } catch (error) {
      toast('平仓失败', `${error.message}（未提交任何卖单，持仓未变动）`, 'error');
    } finally {
      state.closingPositions.delete(sym);
      renderPositions();
    }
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
  setText('#orderEstimate', money(finiteNum($('#orderPrice').value, 0) * finiteNum($('#orderQuantity').value, 0)));
}

function drawLineChart(canvas, points, color, referenceValue = null) {
  if (!canvas || canvas.offsetWidth === 0) return;
  const { ctx, width, height, dpr } = prepareCanvas(canvas);
  ctx.clearRect(0, 0, width, height);
  const chartPoints = (points || []).filter(item => Number.isFinite(parseStrictFinite(item?.equity)));
  if (!chartPoints.length) {
    ctx.fillStyle = '#a5aab7';
    ctx.font = `${12*dpr}px system-ui`;
    ctx.textAlign = 'center';
    ctx.fillText('暂无有效净值数据', width / 2, height / 2);
    ctx.textAlign = 'left';
    canvas._equityChartMeta = { points: [], coords: [] };
    return;
  }
  const pad = { l: 58*dpr, r: 18*dpr, t: 18*dpr, b: 34*dpr };
  const plotW = width - pad.l - pad.r, plotH = height - pad.t - pad.b;
  const values = chartPoints.map(item => parseStrictFinite(item.equity));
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
    } else if (points.length === 1) {
      const p = points[0];
      ctx.beginPath(); ctx.arc(p.x, p.y, 2.5*dpr, 0, Math.PI*2); ctx.fillStyle=color; ctx.fill(); ctx.strokeStyle='white'; ctx.lineWidth=1.5*dpr; ctx.stroke();
    }
  });
  if (coords.length) { const p=coords.at(-1); ctx.beginPath(); ctx.arc(p.x,p.y,3*dpr,0,Math.PI*2); ctx.fillStyle=color; ctx.fill(); ctx.strokeStyle='white'; ctx.lineWidth=2*dpr; ctx.stroke(); }
  if (chartPoints[0]?.recorded_at) {
    ctx.fillStyle='#9aa1b1'; ctx.font=`${10*dpr}px system-ui`;
    const multiDay = new Date(times[0]).toDateString() !== new Date(times.at(-1)).toDateString();
    const labels = [chartPoints[0], chartPoints[Math.floor((chartPoints.length-1)/2)], chartPoints.at(-1)];
    labels.forEach((item,index) => {
      ctx.textAlign = index === 0 ? 'left' : index === 2 ? 'right' : 'center';
      const x = index === 0 ? pad.l : index === 2 ? width-pad.r : pad.l+plotW/2;
      ctx.fillText(chartTimeLabel(item.recorded_at, multiDay || (chartPoints.length > 2 && index === 0)), x, height-8*dpr);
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
  const pad={l:45*dpr,r:12*dpr,t:18*dpr,b:27*dpr}, plotW=Math.max(1,width-pad.l-pad.r), plotH=Math.max(1,height-pad.t-pad.b);
  const finiteValues = (values || []).map(parseStrictFinite).filter(Number.isFinite);
  if (!finiteValues.length) { ctx.fillStyle='#a5aab7'; ctx.font=`${12*dpr}px system-ui`; ctx.textAlign='center'; ctx.fillText('产生卖出成交后显示逐笔盈亏',width/2,height/2); ctx.textAlign='left'; return; }
  let visibleValues = finiteValues;
  const gap = visibleValues.length > 60 ? 1*dpr : (visibleValues.length > 35 ? 2*dpr : 4*dpr);
  const minBarW = 2*dpr;
  let barW = (plotW - gap*(visibleValues.length - 1)) / visibleValues.length;
  if (barW < minBarW) {
    const maxVisible = Math.max(1, Math.floor((plotW + gap) / (minBarW + gap)));
    visibleValues = visibleValues.slice(-maxVisible);
    barW = (plotW - gap*(visibleValues.length - 1)) / visibleValues.length;
  }
  const maxAbs=Math.max(1,...visibleValues.map(Math.abs)), zero=pad.t+plotH/2; ctx.strokeStyle='#dfe2ea'; ctx.beginPath(); ctx.moveTo(pad.l,zero);ctx.lineTo(width-pad.r,zero);ctx.stroke();
  visibleValues.forEach((v,i)=>{ const h=Math.abs(v)/maxAbs*plotH*.43, x=pad.l+i*(barW+gap), y=v>=0?zero-h:zero; ctx.fillStyle=v>=0?'#0ab58b':'#ef5267'; roundRect(ctx,x,y,barW,h,Math.min(2*dpr,barW/2)); ctx.fill(); });
}

function prepareCanvas(canvas) {
  const dpr = Math.min(2, window.devicePixelRatio || 1), width=Math.max(10,canvas.clientWidth)*dpr, height=Math.max(10,canvas.clientHeight)*dpr;
  if (canvas.width !== width || canvas.height !== height) { canvas.width=width;canvas.height=height; }
  return { ctx: canvas.getContext('2d'), width, height, dpr };
}
function roundRect(ctx,x,y,w,h,r){ if(h<1)return;ctx.beginPath();ctx.roundRect?ctx.roundRect(x,y,w,h,r):ctx.rect(x,y,w,h); }

function safeClassToken(value) { return String(value ?? '').replace(/[^A-Za-z0-9_-]/g, ''); }
function parseStrictFinite(value) {
  if (value === null || value === undefined || typeof value === 'boolean') return NaN;
  if (typeof value === 'string' && value.trim() === '') return NaN;
  const n = Number(value);
  return Number.isFinite(n) ? n : NaN;
}
function finiteNum(value, fallback = 0) {
  const n = parseStrictFinite(value);
  return Number.isFinite(n) ? n : fallback;
}
function stockCell(item) { const sym = String(item?.symbol ?? ''); return `<div class="stock-cell"><div class="stock-logo">${escapeHtml(sym.slice(-2))}</div><div><strong>${escapeHtml(item?.name || sym)}</strong><small>${escapeHtml(sym)}</small></div></div>`; }
function emptyRow(cols, text) { return `<tr class="empty-row"><td colspan="${cols}">${escapeHtml(text)}</td></tr>`; }
function emptyBox(text) { return `<div class="empty-state"><strong>${escapeHtml(text)}</strong></div>`; }
function setText(selector, value) { const node=$(selector); if(node) node.textContent=value; }
function setPnl(selector, value, prominent=false) { const node=$(selector); node.textContent=signedMoney(value); node.className=signClass(value)+(prominent?' metric-value':''); }
function signClass(value) { const n=finiteNum(value,0); return n>0?'positive':n<0?'negative':''; }
function money(value) { return new Intl.NumberFormat('zh-CN',{style:'currency',currency:'CNY',minimumFractionDigits:2}).format(finiteNum(value,0)); }
function signedMoney(value) { const n=finiteNum(value,0); return `${n>0?'+':''}${money(n)}`; }
function compactMoney(value) { const n=finiteNum(value,0); return Math.abs(n)>=10000?`¥${num(n/10000,1)}万`:`¥${num(n,0)}`; }
function num(value,digits=2){ return finiteNum(value,0).toLocaleString('zh-CN',{minimumFractionDigits:digits,maximumFractionDigits:digits}); }
function signed(value,digits=2){ const n=finiteNum(value,0);return `${n>0?'+':''}${num(n,digits)}`; }
function price(value){ if(value==null||value===''||typeof value==='boolean')return '—'; const n=Number(value); return Number.isFinite(n)?num(n,2):'—'; }
function costPrice(value){ if(value==null||value===''||typeof value==='boolean')return '—'; const n=Number(value); return Number.isFinite(n)?num(n,3):'—'; }
function optionalPrice(value){ if(value==null||value===''||typeof value==='boolean')return '—'; const n=Number(value); return (Number.isFinite(n)&&n!==0)?num(n,2):'—'; }
function livePriceCell(item){ return `<div class="quote-price"><strong>${price(item.last_price)}</strong><small>${item.quote_available ? `${state.data?.realtime?.market_status === 'trading' ? '实时' : '快照'} ${escapeHtml(clockTime(item.quote_time))}` : '缓存日K价'}</small></div>`; }
function clockTime(value){ return value ? String(value).slice(11,19) : '—'; }
function compactVolume(value){ const n=finiteNum(value,0); return n>=10000?`${num(n/10000,2)}万手`:`${num(n,0)}手`; }
function compactAmount(value){ const n=finiteNum(value,0); return n>=100000000?`${num(n/100000000,2)}亿`:n>=10000?`${num(n/10000,1)}万`:num(n,0); }
function profitFactor(value){ if(value==null||value===''||typeof value==='boolean')return '—';const n=Number(value);if(!Number.isFinite(n))return n===Infinity?'∞':'—';if(n>=999)return '∞';return num(n,2); }
function sideName(side){ return side==='BUY'?'买入':'卖出'; }
function statusName(status){ return ({NEW:'新建',PENDING:'待触发',FILLED:'已成交',CANCELLED:'已撤销',EXPIRED:'已过期',REJECTED:'已拒绝'})[status]||status; }
function orderTypeName(type){ return ({MARKET:'下次开盘执行',STOP:'策略条件单',LIMIT:'普通限价单',CONDITION_UP:'上涨触发条件单',CONDITION_DOWN:'下跌触发条件单'})[type]||type; }
function sourceName(source){ return ({MANUAL:'手动',AUTO_SIGNAL:'自动选股',RISK_ENGINE:'止损/风控卖出',ROUTE_EXIT:'换策略卖出',BEAR_SLEEVE_EXIT:'熊市到期卖出',DRAGON_ULTRASHORT_EXIT:'热门龙头卖出',CROWDING_EXIT:'抱团龙头卖出',VOLUME_STAGNATION_EXIT:'放量滞涨止盈',TREND_PROFIT_TRAIL:'盈利回落锁利'})[source]||source; }
function eventCategoryName(cat){
  const key = String(cat || '').toUpperCase();
  return ({
    ACCOUNT: '账户收尾',
    CASH_SWEEP: '闲钱理财',
    CORP_ACTION: '分红送转',
    ORDER: '挂单变动',
    TRADE: '成交记录',
    RISK: '风控提醒',
    SCAN: '全市场扫描',
    SIGNAL: '选股信号',
    STRATEGY: '策略切换',
    MARKET: '大盘状态',
    QUOTE: '行情状态',
    SYSTEM: '系统运行',
    ETF: '避险ETF',
  })[key] || cat || '系统';
}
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
  return item?.label||({trend_pullback:'趋势回调',range_rotation_sentiment:'横盘轮动',leader_breakout_sentiment:'快速突破',small_cap_reversal:'小市值反转',crowding_momentum:'抱团龙头',bear_cash_sleeve:'熊市空窗双引擎',dragon_ultrashort:'人气龙头超短'})[key]||key;
}
function plainLanguage(value){
  return String(value??'')
    .replace(/EMA(\d+)/gi,'$1日均线')
    .replace(/MA(\d+)/gi,'$1日均线')
    .replace(/(\d+(?:\.\d+)?)ATR\b/gi,'$1倍平均波动')
    .replace(/ATR(\d+)/gi,'$1日平均波动')
    .replace(/ATR/gi,'平均波动')
    .replace(/TP1/gi,'第一盈利目标')
    .replace(/TP2/gi,'第二盈利目标')
    .replace(/PF\b/gi,'赚亏金额比')
    .replace(/(\d+(?:\.\d+)?)R\b/g,'$1倍初始风险')
    .replace(/volume_dynamic/gi,'量价共振')
    .replace(/barbwire/gi,'窄幅震荡')
    .replace(/原始分/g,'基础评分')
    .replace(/结构止损/g,'近期低点止损价')
    .replace(/量比/g,'成交量倍数')
    .replace(/(?<!历史)最大回撤/g,'历史最大下跌')
    .replace(/Level-1/gi,'秒级快照')
    .replace(/VWAP/gi,'分时均价线')
    .replace(/\bT-1\b/g,'前一个交易日')
    .replace(/(\d+(?:\.\d+)?)bp\b/gi,'万分之$1')
    .replace(/由F5国债\+黄金ETF（([^）]+)）逆波防守/g,'按稳健比例放进国债和黄金ETF（$1）避险')
    .replace(/F5\s*国债\+黄金逆波防守ETF/g,'国债+黄金避险ETF')
    .replace(/F5\s*国债\+黄金ETF/g,'国债+黄金避险ETF')
    .replace(/F5防守ETF/g,'国债/黄金避险ETF')
    .replace(/以\s*T\+0\s*国债ETF（511010）\+\s*黄金ETF（518880）按近\s*60\s*日波动率倒数风险平价打底（替代原选股慢牛）/g,'用当天可买卖的国债ETF（511010）和黄金ETF（518880）避险打底，谁更稳、走势更强就多配谁')
    .replace(/按近\s*60\s*日波动率倒数风险平价打底（替代原选股慢牛）/g,'谁更稳、走势更强就多配谁来避险打底')
    .replace(/\+¥-/g,'-¥')
    .replace(/逆波防守/g,'按稳健度配比避险')
    .replace(/逆波定权/g,'按波动自动配比')
    .replace(/风险平价/g,'按波动稳健配比')
    .replace(/趋势未保本总风险敞口门控/g,'趋势总止损风险控制')
    .replace(/日终闲置现金增强\(511880\/实盘511880,\s*([^)]+)\)/g,'收盘后闲钱理财计息（银华日利 511880，$1）')
    .replace(/日终闲置现金增强/g,'收盘后闲钱理财计息')
    .replace(/盘后独立账户收尾完成（([^）]+)）/g,'今日盘后对账收尾完成（$1）')
    .replace(/，与全市场扫描解耦/g,'，不受选股扫描卡顿影响')
    .replace(/250日回撤=/g,'近一年高点回落 ')
    .replace(/斜率=/g,'走势方向 ')
    .replace(/FRONT4/gi,'前4排精选')
    .replace(/PEER_RES/gi,'同板块涨停共振')
    .replace(/\brange\b/gi,'横盘')
    .replace(/\bbull\b/gi,'牛市')
    .replace(/\bbear\b/gi,'熊市')
    .replace(/横截面/g,'全市场排名')
    .replace(/周频/g,'每周一次')
    .replace(/CPPI回撤安全垫/gi,'按回落自动降仓保护')
    .replace(/CPPI上限/gi,'熊市股票仓位上限')
    .replace(/CPPI/gi,'动态控仓')
    .replace(/市场宽度/g,'上涨股票占比')
    .replace(/保持现金/g,'暂停买新股')
    .replace(/弱势横盘现金/g,'弱势横盘熊市风险防御')
    .replace(/隐藏过渡：现金/g,'熊市恢复缓冲期（防御）')
    .replace(/：现金/g,'：存在熊市风险');
}
function shortDate(value){ return String(value).replace('T',' ').slice(0,16); }
function formatTime(value){ return value?String(value).replace('T',' ').slice(0,19):'—'; }
function optionalNumber(selector){ const value=$(selector).value;return value===''?null:Number(value); }
function escapeHtml(value){ return String(value??'').replace(/[&<>'"]/g,char=>({'&':'&amp;','<':'&lt;','>':'&gt;',"'":'&#39;','"':'&quot;'}[char])); }
function debounce(fn, wait){ let timer;return (...args)=>{clearTimeout(timer);timer=setTimeout(()=>fn(...args),wait);}; }
function toast(title,message,type='') { const node=document.createElement('div');node.className=`toast ${safeClassToken(type)}`;node.innerHTML=`<strong>${escapeHtml(title)}</strong><p>${escapeHtml(message)}</p>`;$('#toastStack').appendChild(node);setTimeout(()=>node.remove(),4800); }
