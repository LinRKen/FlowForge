const pkg = require('../package.json');
const channels = require('../channels.json');
const key = pkg.flowforgeChannel || 'stable';
if (!Object.hasOwn(channels, key)) throw new Error('Unknown FlowForge channel: ' + key);
const profile = channels[key];
module.exports = { ...profile, key, backendUrl: 'http://127.0.0.1:' + profile.port };
