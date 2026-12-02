const $ = id => document.getElementById(id);
const player = $('player');
const fields = [...document.querySelectorAll('[data-field]')];
const buttons = [...document.querySelectorAll('[data-sec]')];
let clips = [];
try { clips = JSON.parse(localStorage.getItem('indomitus.timeline.v1') || '[]'); } catch {}
let soundtrack = null;
try { soundtrack = JSON.parse(localStorage.getItem("indomitus.soundtrack.v1") || "null"); } catch {}
let selected = clips.length ? 0 : -1;
let preset = 30;
let busy = false;
let showingExport = false;
let timelinePlayback = false;
let positionAfterLoad = null;
const current = () => clips[selected];
const length = clip => (clip.end - clip.start) / clip.speed;

function notify(message, error = false) {
  $('status').textContent = message;
  $('status').classList.toggle('error', error);
}
function save() {
  try { localStorage.setItem('indomitus.timeline.v1', JSON.stringify(clips)); localStorage.setItem('indomitus.soundtrack.v1', JSON.stringify(soundtrack)); } catch {}
}
function render() {
  const clip = current();
  $('play-all').disabled = !clips.length;
  $('music-name').textContent = soundtrack?.name || 'No soundtrack';
  $('music-gain-wrap').hidden = $('music-remove').hidden = !soundtrack;
  $('music-gain').value = Math.round((soundtrack?.gain ?? .2) * 100);
  $('controls').disabled = !clip;
  $('select-hint').textContent = clip ? clip.name : 'Select a clip on the timeline.';
  for (const field of fields) {
    const key = field.dataset.field;
    field.value = clip ? (key === 'gain' ? Math.round(clip.gain * 100) : clip[key]) : '';
    if (clip && ['start', 'end'].includes(key)) field.max = clip.duration.toFixed(2);
  }
  $('export').disabled = busy || !clips.length;
  $('clear').disabled = busy || !clips.length;
  $('left').disabled = selected <= 0;
  $('right').disabled = selected >= clips.length - 1;
  const total = clips.reduce((sum, item) => sum + length(item), 0);
  $('count').textContent = `${clips.length} ${clips.length === 1 ? 'clip' : 'clips'} · ${total.toFixed(2)} s`;
  const tracks = $('tracks');
  tracks.replaceChildren();
  if (!clips.length) {
    const msg = document.createElement('span');
    msg.className = 'track-empty';
    msg.textContent = 'Your generated and imported clips appear here.';
    tracks.append(msg);
  }
  clips.forEach((item, i) => {
    const block = document.createElement('button');
    block.className = 'clip';
    block.style.width = Math.min(360, Math.max(128, length(item) * 17)) + 'px';
    block.setAttribute('aria-pressed', String(i === selected));
    block.textContent = item.name;
    const detail = document.createElement('small');
    detail.textContent = `${i + 1} · ${length(item).toFixed(2)} s`;
    block.append(detail);
    block.onclick = () => { selected = i; timelinePlayback = false; showClip(); render(); };
    tracks.append(block);
  });
}
function show(url, start = 0, play = false) {
  $('empty').hidden = Boolean(url);
  player.hidden = !url;
  if (!url) {
    player.pause();
    player.removeAttribute('src');
    player.load();
    return;
  }
  const apply = () => {
    player.currentTime = start;
    if (play) player.play().catch(() => {});
  };
  if (player.getAttribute('src') === url && player.readyState >= 1) apply();
  else {
    positionAfterLoad = apply;
    player.src = url;
  }
}
player.addEventListener('loadedmetadata', () => {
  positionAfterLoad?.();
  positionAfterLoad = null;
});
function showClip(play = false) {
  showingExport = false;
  const clip = current();
  show(clip?.url, clip?.start, play);
  player.playbackRate = clip?.speed || 1;
  player.volume = Math.min(1, clip?.gain ?? 1);
}
function nextClip() {
  if (selected < clips.length - 1) {
    selected++;
    showClip(true);
    render();
  } else {
    timelinePlayback = false;
    player.pause();
  }
}
player.addEventListener('ended', () => { if (timelinePlayback && !showingExport) nextClip(); });
player.addEventListener('timeupdate', () => {
  const clip = current();
  if (!clip || showingExport || player.paused || player.currentTime < clip.end) return;
  if (timelinePlayback) nextClip();
  else player.pause();
});
$('play-all').onclick = () => {
  if (!clips.length) return;
  selected = 0;
  timelinePlayback = true;
  showClip(true);
  render();
};
function add(result, name) {
  clips.push({url: result.url, name, duration: result.duration, start: 0,
    end: result.duration, speed: 1, gain: 1, caption: ''});
  selected = clips.length - 1;
  showClip();
  save();
  render();
}
function markEdited() {
  $('download').hidden = true;
  save();
  render();
}
buttons.forEach(button => {
  button.onclick = () => {
    preset = button.dataset.sec === 'custom' ? 'custom' : Number(button.dataset.sec);
    $('custom').hidden = preset !== 'custom';
    buttons.forEach(item => item.setAttribute('aria-pressed', String(item === button)));
    if (preset === 'custom') $('seconds').focus();
  };
});
function updateEstimate() {
  const secs = preset === 'custom' ? Number($('seconds').value) || 30 : preset;
  const story = $('format').value === 'animated_story';
  const shots = story ? Math.max(4, Math.min(24, Math.round(secs / 2.8))) : 6;
  let usd = shots * 0.07;
  const veo = $('premium').checked ? 4 : 1;  // premium Veo costs ~4x per second
  if (story) {
    usd += 4 * 0.07 + 0.06 + shots * 0.002;
    if ($('motion').checked) usd += shots * 0.41 * veo;
    else if ($('hook').checked) usd += 0.81;
    $('estimate').textContent = `About $${usd.toFixed(2)} before retries`;
  } else {
    if ($('motion').checked) usd += shots * 6 * 0.10 * veo;
    else if ($('hook').checked) usd += 0.40;
    $('estimate').textContent = `About $${usd.toFixed(2)}`;
  }
}
$('format').onchange = updateEstimate;
document.querySelectorAll('input[name=quality], input[name=motionmode]').forEach(r => r.addEventListener('change', updateEstimate));
const syncRealNote = () => { $('realnote').hidden = !$('style').value.startsWith('ultra'); };
$('style').addEventListener('change', syncRealNote);
setTimeout(syncRealNote, 0);
$('seconds').oninput = updateEstimate;
buttons.forEach(b => b.addEventListener('click', updateEstimate));
setTimeout(updateEstimate, 0);
fields.forEach(field => {
  field.onchange = () => {
    const clip = current();
    if (!clip) return;
    const key = field.dataset.field;
    const val = Number(field.value);
    if (key === 'caption') clip.caption = field.value;
    else if (key === 'gain') clip.gain = Math.min(2, Math.max(0, val / 100));
    else if (key === 'start') {
      clip.start = Math.min(clip.end - .09, Math.max(0, val));
      if (!showingExport) player.currentTime = clip.start;
    } else if (key === 'end') clip.end = Math.min(clip.duration, Math.max(clip.start + .09, val));
    else clip.speed = val;
    if (!showingExport) {
      player.playbackRate = clip.speed;
      player.volume = Math.min(1, clip.gain);
    }
    markEdited();
  };
});
function move(delta) {
  const target = selected + delta;
  if (!current() || target < 0 || target >= clips.length) return;
  [clips[selected], clips[target]] = [clips[target], clips[selected]];
  selected = target;
  markEdited();
}
$('left').onclick = () => move(-1);
$('right').onclick = () => move(1);
$('duplicate').onclick = () => {
  if (!current()) return;
  clips.splice(selected + 1, 0, {...current()});
  selected++;
  markEdited();
};
$('split').onclick = () => {
  const clip = current();
  const time = player.currentTime;
  if (!clip || showingExport || time <= clip.start + .09 || time >= clip.end - .09) {
    notify('Move the playhead inside the selected clip to split it.', true);
    return;
  }
  clips.splice(selected + 1, 0, {...clip, start: time});
  clip.end = time;
  selected++;
  showClip();
  markEdited();
};
$('remove').onclick = () => {
  if (!current()) return;
  clips.splice(selected, 1);
  selected = Math.min(selected, clips.length - 1);
  showClip();
  markEdited();
};
$('clear').onclick = () => {
  if (!confirm('Clear all clips from this timeline? Imported files stay on this computer.')) return;
  clips = [];
  selected = -1;
  showClip();
  markEdited();
};
async function request(path, options) {
  const response = await fetch(path, options);
  const result = await response.json();
  if (!response.ok) throw new Error(result.error || 'Request failed.');
  return result;
}
async function job(path, data) {
  const {id} = await request(path, {method: 'POST', headers: {'Content-Type':'application/json'}, body: JSON.stringify(data)});
  while (true) {
    const state = await request('/api/jobs/' + id);
    notify(state.stage);
    if (state.state === 'failed') throw new Error(state.error);
    if (state.state === 'done') return state;
    await new Promise(resolve => setTimeout(resolve, 850));
  }
}
async function perform(action) {
  if (busy) return;
  busy = true;
  $('generate').querySelector('button[type=submit]').disabled = true;
  $('import').disabled = $('music').disabled = true;
  render();
  try { await action(); } catch (error) { notify(error.message, true); }
  finally {
    busy = false;
    $('generate').querySelector('button[type=submit]').disabled = false;
    $('import').disabled = $('music').disabled = false;
    render();
  }
}
$('generate').onsubmit = event => {
  event.preventDefault();
  const idea = $('idea').value.trim();
  const seconds = preset === 'custom' ? Number($('seconds').value) : preset;
  if ((!idea && !genAudio) || !Number.isInteger(seconds) || seconds < 8 || seconds > 120) {
    notify('Enter a brief and a whole duration from 8 to 120 seconds.', true);
    return;
  }
  perform(async () => {
    notify('Starting generation…');
    const result = await job('/api/generate', {idea, seconds,
      language: $('language').value.toLowerCase(), format: $('format').value,
      style: $('style').value, hook: $('hook').checked, motion: $('motion').checked, premium: $('premium').checked, draft: $('draft').checked,
      audio: genAudio ? genAudio.url : null});
    add(result, idea.slice(0, 42));
    notify(`Reel ready · ${result.duration.toFixed(2)} s`);
    if (result.review?.warnings.length) {
      const {motion_shots, total_shots, warnings} = result.review;
      $('status').append(` ? ${motion_shots}/${total_shots} motion shots ? ${warnings.join(' ')}`);
    }
  });
};
$('import').onclick = () => $('file').click();
$('file').onchange = () => {
  const file = $('file').files[0];
  $('file').value = '';
  if (!file) return;
  perform(async () => {
    notify('Importing video…');
    add(await request('/api/upload', {method:'POST', body:file}), file.name);
    notify('Clip added to timeline.');
  });
};
$('music').onclick = () => $('music-file').click();
$('music-file').onchange = () => {
  const file = $('music-file').files[0];
  $('music-file').value = '';
  if (!file) return;
  perform(async () => {
    notify('Importing soundtrack...');
    soundtrack = {...await request('/api/audio', {method:'POST', body:file}), name:file.name, gain:.2};
    markEdited();
    notify('Soundtrack added. Export to hear the mix.');
  });
};
$('music-gain').onchange = () => {
  if (soundtrack) soundtrack.gain = Math.max(0, Math.min(100, Number($('music-gain').value))) / 100;
  markEdited();
};
let genAudio = null;
$('genaudio').onchange = () => {
  const file = $('genaudio').files[0];
  if (!file) return;
  perform(async () => {
    notify('Uploading your audio...');
    genAudio = await request('/api/audio', {method:'POST', body:file});
    $('genaudio-info').textContent = `Using ${file.name} (${genAudio.duration.toFixed(1)} s). Length follows your audio.`;
    $('genaudio-remove').hidden = false;
    notify('Audio ready. Describe the scene and generate.');
  });
};
$('genaudio-remove').onclick = () => {
  genAudio = null; $('genaudio').value = ''; $('genaudio-remove').hidden = true;
  $('genaudio-info').textContent = 'Upload a voice recording, dialogue or song.';
};
$('music-remove').onclick = () => { soundtrack = null; markEdited(); };
$('export').onclick = () => perform(async () => {
  notify('Starting export…');
  const result = await job('/api/export', {clips, soundtrack});
  showingExport = true;
  timelinePlayback = false;
  show(result.url);
  player.volume = 1;
  player.playbackRate = 1;
  $('download').href = result.url;
  $('download').hidden = false;
  notify(`Export ready · ${result.duration.toFixed(2)} s`);
});
showClip();
render();
