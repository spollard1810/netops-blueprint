const $ = selector => document.querySelector(selector);
let target = '/api/cameras', timer, request;
function row(parent, values, header = false) {
  const tr = document.createElement('tr');
  for (const value of values) {
    const cell = document.createElement(header ? 'th' : 'td');
    cell.textContent = value ?? '—';
    tr.append(cell);
  }
  parent.append(tr);
  return tr;
}
async function refresh() {
  clearTimeout(timer);
  request?.abort();
  const controller = request = new AbortController();
  const cameras = target === '/api/cameras';
  $('#status').textContent = 'Updating…';
  try {
    const response = await fetch(target, {signal: controller.signal});
    if (!response.ok) throw Error(response.status === 422 ? 'Enter a complete MAC address.' : 'Data unavailable.');
    const data = await response.json();
    if (controller !== request) return;
    $('#mode').textContent = data.demo ? 'OFFLINE SAMPLE' : 'NETDISCO / AXIS';
    $('h2').textContent = cameras ? 'Camera fleet' : 'MAC location history';
    $('thead').replaceChildren(); $('tbody').replaceChildren();
    row($('thead'), cameras ? ['Camera','MAC','Recorder / port','Firmware','PoE','Last switch / port','Review'] : ['Switch','Port','VLAN','Last seen (UTC)','State'],true);
    for (const item of data.results) {
      const values = cameras ? [item.name,item.mac,item.recorder+' / '+item.port,item.firmware,item.poe?.description,item.last && item.last.device+' / '+item.last.port,item.issues.join(' · ') || 'No exceptions'] : [item.device,item.port,item.vlan,item.seen,item.stale ? 'Stale' : item.active ? 'Active' : 'Historical'];
      if (cameras && item.poe?.watts) values[4] += ' · '+item.poe.watts+' W';
      const tr = row($('tbody'),values);
      if (item.stale || item.issues?.length) tr.lastChild.className = 'notice';
    }
    $('#status').textContent = data.results.length+' observations · Checked '+new Date(data.checked).toLocaleString();
  } catch (error) {
    if (controller !== request) return;
    $('thead').replaceChildren(); $('tbody').replaceChildren();
    $('#status').textContent = error.message;
  } finally {
    if (controller === request) timer = setTimeout(refresh,15000);
  }
}
$('form').onsubmit = event => {event.preventDefault();target='/api/mac/'+encodeURIComponent($('#mac').value.trim());refresh()};
$('#cameras').onclick = () => {target='/api/cameras';refresh()};
refresh();