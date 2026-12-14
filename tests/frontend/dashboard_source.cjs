// Execute the same ordered sources as /assets/app.js and both HTML exporters.
const fs = require('node:fs');
const path = require('node:path');
const dir = path.join(__dirname, '..', '..', 'web', 'assets');
const files = require('../../web/assets/dashboard_scripts.json');
module.exports = files.map(file => fs.readFileSync(path.join(dir, file), 'utf8')).join('\n;\n');
