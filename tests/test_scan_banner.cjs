const fs = require('node:fs');
const vm = require('node:vm');
const assert = require('node:assert/strict');
const path = require('node:path');
const context = vm.createContext({ document: { addEventListener() {} }, console });
vm.runInContext(fs.readFileSync(path.join(__dirname, '../web/app.js'), 'utf8'), context);
function banner(status) {
  context.inputStatus = status;
  return vm.runInContext('scanBannerState(inputStatus)', context);
}
assert.equal(banner({ stage: 'idle' }).title, '规则引擎已就绪');
assert.equal(banner({ stage: 'data_error' }).warning, true);
assert.notEqual(banner({ stage: 'data_error' }).title, '规则引擎已就绪');
const issue = { name: '日K检查', error: '行情连接中途断开', retry_at: '2026-09-30T10:30:00' };
const failed = banner({ stage: 'complete', background_checks: [issue] });
assert.equal(failed.warning, true);
assert.match(failed.message, /10:30:00后重试/);
assert.match(banner({ running: true, background_checks: [issue] }).title, /扫描中.*异常/);
assert.equal(banner({ stage: 'complete', background_checks: [{ name: '日K检查', error: null }] }).warning, false);
assert.equal(banner({ stage: 'partial' }).title, '扫描完成 · 部分股票失败');
console.log('scan banner: 8 assertions passed');
