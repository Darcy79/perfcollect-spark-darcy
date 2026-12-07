// Exercise the bundled ECharts dataZoom processor with both chart axis types.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const assets = path.join(__dirname, '..', 'web', 'assets');
const echarts = require(path.join(assets, 'echarts.min.js'));
globalThis.window = globalThis;
new Function(fs.readFileSync(path.join(assets, 'app.js'), 'utf8'))();

const times = Array.from({length: 701}, (_, index) => index / 10);
for (const type of ['category', 'value']) {
  const frameValues = times.map((_, index) => index === 574 ? 2778.26 : 40 + index % 6);
  const series = [
    {name: 'P50', data: times.map((_, index) => index % 19 ? 16 + index % 9 : null)},
    {name: 'P95', data: times.map((_, index) => 27 + index % 13)},
    {name: 'Max', data: frameValues},
  ];
  if (type === 'value') {
    for (const line of series) line.data = line.data.map((value, index) => [times[index], value]);
  }
  const xAxis = type === 'category' ? {type, data: times.map(String)} : {type, min: 0, max: 70};
  for (const mode of ['linear', 'auto', 'symlog', 'capped']) {
    const chart = echarts.init(null, null, {renderer: 'svg', ssr: true, width: 1260, height: 220});
    try {
      chart.setOption(PerfCharts.metricOption({
        xAxis, yAxis: {type: 'value', min: 0, name: 'ms'},
        frameTimeMs: true, zoom: true, scaleEligible: true, axisMode: mode, series,
      }));
      const upper = () => chart.getModel().getComponent('yAxis').axis.scale.getExtent()[1];
      const zoom = (start, end) => chart.dispatchAction({type: 'dataZoom', start, end}, {silent: true});
      const full = upper();
      zoom(1, 68); // approximately 1–48 s
      const tight = upper();
      assert.ok(tight < full, type + ' ' + mode + ' contracts without the peak');
      if (mode === 'linear') assert.equal(tight, 50);
      zoom(70, 95);
      assert.equal(upper(), full, type + ' ' + mode + ' regains the peak while panning');
      zoom(1, 68);
      assert.equal(upper(), tight);
      zoom(0, 100);
      assert.equal(upper(), full);
      assert.equal(frameValues[574], 2778.26);
    } finally {
      chart.dispose();
    }
  }
}
console.log('Frame time viewport passes for category and value axes in all four modes.');
