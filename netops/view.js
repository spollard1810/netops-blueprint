const $ = selector => document.querySelector(selector);
let watched = '', timer, request, displayed, page = 'recorders';

function row(parent, values, labels) {
  const tr = document.createElement('tr');
  values.forEach((value, index) => {
    const cell = document.createElement(labels ? 'td' : 'th');
    if (labels) cell.dataset.label = labels[index];
    if (value instanceof Node) cell.append(value);
    else cell.textContent = value ?? '—';
    tr.append(cell);
  });
  parent.append(tr);
  return tr;
}

function show(next,mac='') {
  page = next;
  watched = mac;
  for (const button of document.querySelectorAll('nav button')) button.setAttribute('aria-pressed',String(button.id === page));
  $('form').hidden = page !== 'history';
  $('#mac').value = mac;
  $('#cameras').hidden = !mac;
  $('#filters').hidden = page !== 'fleet';
  $('h2').textContent = page === 'recorders' ? 'Network video recorders' : page === 'fleet' ? 'Camera fleet' : mac ? 'History · ' + mac : 'MAC history';
  $('h2').focus({preventScroll:true});
  displayed = undefined;
  $('thead').replaceChildren(); $('tbody').replaceChildren();
  refresh();
}

function macLink(value) {
  const button = document.createElement('button');
  button.className = 'link'; button.textContent = value;
  button.setAttribute('aria-label','Watch ' + value);
  button.onclick = () => show('history',value);
  return button;
}

function render(data) {
  const labels = page === 'recorders' ? ['NVR','Address','Model','Serial','Firmware','Cameras','Status'] : watched ? ['Switch','Port','VLAN','Last seen (UTC)','State'] :
    ['Camera','MAC address','NVR port','Firmware','PoE','Switch / port','Last seen (UTC)','Review'];
  const snapshot = JSON.stringify(data.results);
  if (displayed === snapshot) return;
  displayed = snapshot;
  $('thead').replaceChildren(); $('tbody').replaceChildren();
  row($('thead'), labels);
  for (const item of data.results) {
    if (page === 'recorders') {
      const button = document.createElement('button');
      button.className = 'link'; button.textContent = item.name;
      button.setAttribute('aria-label','Show cameras on ' + item.name);
      button.onclick = () => {$('#filter').value = item.name+'.'; show('fleet')};
      const tr = row($('tbody'),[button,item.address,item.model,item.serial,item.firmware,item.cameras,item.status],labels);
      tr.lastChild.className = item.status === 'Available' ? 'good' : 'notice';
      continue;
    }
    const values = watched ? [item.device,item.port,item.vlan,item.seen && new Date(item.seen).toISOString().slice(0,19).replace('T',' '),item.stale ? 'Stale' : item.active ? 'Active' : 'Historical'] :
      [item.name,macLink(item.mac),item.port,item.firmware,item.poe?.description,
       item.last && item.last.device+' / '+item.last.port+(item.last.stale ? ' (stale)' : ''),
       item.last?.seen ? new Date(item.last.seen).toISOString().slice(0,19).replace('T',' ') : 'Never',item.issues.join(' · ') || 'No exceptions'];
    if (item.poe?.watts) values[4] += ' · '+item.poe.watts+' W';
    const tr = row($('tbody'),values,labels);
    if (item.stale || item.issues?.length) tr.lastChild.className = 'notice';
  }
}

async function get(path, signal) {
  const response = await fetch(path,{signal,redirect:'manual'});
  if (response.type === 'opaqueredirect' || [401,403].includes(response.status)) {
    $('#login').hidden = false;
    throw Error('Session expired or access denied. Sign in with an authorized account.');
  }
  if (!response.ok) throw Error(response.status === 422 ? 'Enter a complete MAC address.' : 'Data unavailable. Check the service status or try again.');
  return response.json();
}

async function refresh() {
  clearTimeout(timer); request?.abort();
  if (document.hidden) return;
  if (page === 'history' && !watched) {
    request = undefined;
    $('#status').textContent = 'Enter a MAC address above or select a camera.';
    $('#message').hidden = true;
    $('#mac').focus();
    return;
  }
  const controller = request = new AbortController();
  $('#message').hidden = true; $('#login').hidden = true;
  if (!displayed) $('#status').textContent = 'Updating…';
  let retry = true;
  try {
    const query = new URLSearchParams({sort:$('#sort').value,q:$('#filter').value.trim()});
    const data = await get(page === 'recorders' ? '/api/recorders' : watched ? '/api/mac/'+encodeURIComponent(watched) : '/api/cameras?'+query,controller.signal);
    if (controller !== request) return;
    $('#mode').textContent = data.demo ? 'Offline sample' : 'Netdisco / AXIS';
    $('#logout').hidden = data.demo;
    render(data);
    const noun = page === 'recorders' ? 'recorder' : watched ? 'observation' : 'camera';
    $('#status').textContent = `${data.results.length} ${noun}${data.results.length === 1 ? '' : 's'} · Checked ${new Date(data.checked).toLocaleTimeString()}`;
    if (!data.results.length) {
      $('#message').textContent = page === 'recorders' ? 'No recorders registered. Open the setup guide.' : watched ? 'No sightings on approved switches. Watching for updates.' : $('#filter').value ? 'No matching camera. Try the NVR name or the full MAC address.' : 'No camera observations yet. Check the setup guide or wait for the next refresh.';
      $('#message').hidden = false;
    }
  } catch (error) {
    if (controller !== request || controller.signal.aborted) return;
    $('thead').replaceChildren(); $('tbody').replaceChildren(); displayed = undefined;
    $('#message').textContent = error.message; $('#message').hidden = false;
    retry = $('#login').hidden && !error.message.includes('MAC address');
    $('#status').textContent = retry ? 'Retrying in 15 seconds' : 'Paused';
  } finally {
    if (controller === request && retry && !document.hidden) timer = setTimeout(refresh,watched || !$('#message').hidden ? 15000 : 5000);
  }
}

$('form').onsubmit = event => {
  event.preventDefault();
  const value = $('#mac').value.trim();
  if (!/^(?:[0-9a-f]{12}|[0-9a-f]{2}([:-])[0-9a-f]{2}(?:\1[0-9a-f]{2}){4}|[0-9a-f]{4}(?:\.[0-9a-f]{4}){2})$/i.test(value)) {
    $('#mac').setCustomValidity('Enter a complete MAC address, such as 02:00:00:00:00:01.');
    $('#mac').reportValidity(); return;
  }
  show('history',value.replace(/[:.-]/g,'').toLowerCase().match(/../g).join(':'));
};
$('#mac').oninput = () => $('#mac').setCustomValidity('');
$('#cameras').onclick = () => show('fleet');
$('#recorders').onclick = () => show('recorders');
$('#fleet').onclick = () => {$('#filter').value = ''; show('fleet')};
$('#history').onclick = () => show('history',watched);
$('#refresh').onclick = refresh;
$('#sort').onchange = refresh;
$('#filter').oninput = () => {clearTimeout(timer);request?.abort();request = undefined;timer = setTimeout(refresh,180)};
$('#setup').onclick = async () => {
  $('dialog').showModal(); $('#readiness').textContent = 'Checking workspace…';
  try {
    const info = await get('/api/setup');
    $('#readiness').textContent = info.demo ? `Offline sample · ${info.devices} devices. No credentials required.` :
      `${info.devices} approved devices · ${info.configured} of ${info.recorders} recorder credential sets supplied. Check the fleet for connection results.`;
  } catch (error) { $('#readiness').textContent = error.message; }
};
$('#close').onclick = () => $('dialog').close();
document.addEventListener('visibilitychange',refresh);
refresh();
