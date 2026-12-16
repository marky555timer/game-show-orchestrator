// Backup-Pi failover panel (2026-11-08, drivers/failover_engine.py).
// Shared by the Remote (index.html) and Setup (setup.html) pages: fills
// <section id="failover-panel"> with who has the show, and -- on the Pi that
// doesn't -- where the other Pi is in the show plus TAKE CONTROL.
(function () {
  const box = document.getElementById('failover-panel');
  if (!box) return;
  let armedUntil = 0;
  let busy = false;
  // RESUME LAST SHOW (2026-11-12) is offered on the Setup page only.
  const onSetup = location.pathname === '/setup';
  let resumeArmedUntil = 0;
  let resumeArmed = '';
  let resumeBusy = false;
  let resumeNote = '';

  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"]/g, c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;'}[c]));
  }
  function mmss(t) {
    t = Math.max(0, Math.round(t || 0));
    return Math.floor(t / 60) + ':' + String(t % 60).padStart(2, '0');
  }
  function ago(s) {
    if (s == null) return 'never';
    s = Math.round(s);
    return s < 90 ? s + 's ago' : Math.round(s / 60) + ' min ago';
  }
  const PHASES = {setup: 'at the show menu', countdown: 'counting down to the start', dark: 'holding BLACK',
                  intro: 'playing the intro', live: 'live', outro: 'in the outro'};

  async function refresh() {
    let d = null;
    try {
      const r = await fetch('/api/failover/status');
      d = await r.json();
    } catch (e) { return; }
    if (!d || !d.enabled) { box.style.display = 'none'; return; }
    box.style.display = '';
    render(d);
  }

  function render(d) {
    const other = d.other;
    const otherName = other ? esc(other.name) : 'The other Pi';
    const otherLine = other
      ? `${otherName}: ${other.age <= 30 ? 'online' : '<b style="color:#ff6b6b">offline</b>'} (checked in ${ago(other.age)})`
      : 'No other Pi has checked in yet.';
    let html = '<h2 style="margin-top:0">Failover</h2>';
    if (!d.reachable) {
      html += `<div style="color:#ffb21e">Can't reach triviacade.com${d.error ? ' (' + esc(d.error) + ')' : ''} &mdash; failover status unknown. This Pi carries on as it is.</div>`;
    }
    if (d.i_own) {
      html += `<div style="color:#5be37d;font-weight:700">This Pi (${esc(d.me.name)}) has the show.</div>`;
      html += `<div style="font-size:.85rem;color:#bbb;margin-top:4px">${otherLine}</div>`;
      html += `<div style="font-size:.8rem;color:#888;margin-top:4px">Backup controls: <a style="color:#46e6ff" href="${esc(d.backup_admin_url)}">${esc(d.backup_admin_url)}</a></div>`;
    } else {
      const owner = d.owner ? esc(d.owner_name || 'The other Pi') : '';
      const p = d.position;
      if (owner && d.owner_alive) {
        html += `<div style="font-weight:700">${owner} is running the show.</div>`;
      } else if (owner) {
        html += `<div style="font-weight:700;color:#ff6b6b">${owner} has gone quiet &mdash; it may be down.</div>`;
      } else {
        html += '<div style="font-weight:700">No Pi has the show right now.</div>';
      }
      if (p) {
        const stale = p.age != null && p.age > 20;
        html += '<div style="margin-top:6px;font-size:.9rem;line-height:1.45">';
        if (p.show) {
          html += `Show <b>${esc(p.show)}</b> &mdash; ${esc(PHASES[p.phase] || p.phase)}${p.background ? ' (after-show music)' : ''}${p.medley ? ' (Dance Medley)' : ''}<br>`;
        } else {
          html += `${esc(PHASES[p.phase] || p.phase)}<br>`;
        }
        if (p.phase === 'live' && p.title) {
          const num = p.song_count ? `Song ${p.song_number || '?'} of ${p.song_count}: ` : '';
          html += `${num}<b>${esc(p.title)}</b>${p.artist ? ' &ndash; ' + esc(p.artist) : ''} (${mmss(p.elapsed)}${p.duration ? ' / ' + mmss(p.duration) : ''})<br>`;
          html += p.next_title ? `Next: ${esc(p.next_title)}${p.next_artist ? ' &ndash; ' + esc(p.next_artist) : ''}<br>`
                               : (p.mode === 'play' ? 'Next: end of the show<br>' : 'Next: picked live<br>');
        }
        html += `${p.players} player${p.players === 1 ? '' : 's'}, round ${p.round}${p.leader ? ', leading: ' + esc(p.leader) : ''}<br>`;
        html += `<span style="color:${stale ? '#ff6b6b' : '#888'};font-size:.8rem">Last report ${ago(p.age)}</span>`;
        html += '</div>';
      }
      const armed = Date.now() < armedUntil;
      html += `<button class="btn big" id="failover-take-btn" style="margin-top:10px;width:100%;font-weight:700;${armed
        ? 'background:#ff3b30;border-color:#ff3b30;color:#fff' : 'background:#4a0f0f;border-color:#ff3b30;color:#ffb6b6'}"
        ${d.taking || busy ? 'disabled' : ''}>${d.taking || busy ? 'TAKING CONTROL...' : armed ? 'TAP AGAIN TO TAKE OVER' : 'TAKE CONTROL'}</button>`;
      html += `<div style="font-size:.78rem;color:#888;margin-top:4px">Runs the show on this Pi (${esc(d.me.name)}) from the next song, with the same players and scores. The other Pi stops.</div>`;
    }
    // 2026-12-15: two saves -- the last show and the one before it -- each picks up where it was.
    const saves = onSetup ? [['last', d.last_show, 'RESUME LAST SHOW'], ['prev', d.prev_show, 'RESUME PREVIOUS SHOW']] : [];
    for (const [which, ls, label] of saves) {
      if (!ls) continue;
      const armed = resumeArmed === which && Date.now() < resumeArmedUntil;
      const when = ls.age < 5400 ? ago(ls.age) : ls.age < 172800 ? Math.round(ls.age / 3600) + ' hours ago' : Math.round(ls.age / 86400) + ' days ago';
      html += '<div style="margin-top:12px;padding-top:10px;border-top:1px solid #333;font-size:.9rem;line-height:1.45">';
      html += `${which === 'prev' ? 'Previous' : 'Last'} show: <b>${esc(ls.show)}</b>${ls.night ? ' (' + esc(ls.night) + ' of the night)' : ''}, saved ${when}<br>`;
      if (ls.phase === 'live' && ls.title) {
        const num = ls.song_count ? `song ${ls.song_number || '?'} of ${ls.song_count}, ` : '';
        html += `It was on ${num}<b>${esc(ls.title)}</b>${ls.artist ? ' &ndash; ' + esc(ls.artist) : ''}<br>`;
      } else {
        html += `It was ${esc(PHASES[ls.phase] || ls.phase)}<br>`;
      }
      html += `Resumes at: <b>${esc(ls.resumes || 'the next song')}</b><br>`;
      html += `${ls.players} player${ls.players === 1 ? '' : 's'}, round ${ls.round}${ls.leader ? ', leading: ' + esc(ls.leader) : ''}`;
      html += '</div>';
      html += `<button class="btn big" id="failover-resume-${which}" style="margin-top:8px;width:100%;font-weight:700;${armed
        ? 'background:#1f9d4d;border-color:#1f9d4d;color:#fff' : 'background:#0f3a1c;border-color:#1f9d4d;color:#b6ffcc'}"
        ${resumeBusy ? 'disabled' : ''}>${resumeBusy ? 'RESUMING...' : armed ? 'TAP AGAIN TO RESUME' : label}</button>`;
    }
    if (saves.some(([, ls]) => ls)) {
      html += '<div style="font-size:.78rem;color:#888;margin-top:4px">Same players, scores, night and questions already asked. A song comes back where it was; a game round starts over with its points undone.</div>';
    }
    if (resumeNote) html += `<div style="margin-top:8px;font-size:.85rem;color:#ff9a9a">${esc(resumeNote)}</div>`;
    if (d.message) html += `<div style="margin-top:8px;font-size:.85rem;color:#ffd27a">${esc(d.message)}</div>`;
    box.innerHTML = html;
    const btn = document.getElementById('failover-take-btn');
    if (btn) btn.onclick = take;
    for (const which of ['last', 'prev']) {
      const rbtn = document.getElementById('failover-resume-' + which);
      if (rbtn) rbtn.onclick = () => resumeLast(which);
    }
  }

  async function take() {
    if (Date.now() >= armedUntil) {
      armedUntil = Date.now() + 4000;
      refresh();
      setTimeout(refresh, 4100);
      return;
    }
    armedUntil = 0;
    busy = true;
    refresh();
    try {
      await fetch('/api/failover/take', {method: 'POST'});
    } catch (e) {}
    setTimeout(() => { busy = false; refresh(); }, 2500);
  }

  async function resumeLast(which) {
    if (resumeArmed !== which || Date.now() >= resumeArmedUntil) {
      resumeArmed = which;
      resumeArmedUntil = Date.now() + 4000;
      refresh();
      setTimeout(refresh, 4100);
      return;
    }
    resumeArmedUntil = 0;
    resumeBusy = true;
    resumeNote = '';
    refresh();
    try {
      const r = await fetch('/api/failover/resume-last?which=' + which, {method: 'POST'});
      const d = await r.json();
      if (!d.ok) resumeNote = d.message || 'Could not resume.';
      else goRemoteWhenRunning();
    } catch (e) { resumeNote = 'Could not reach the show machine.'; }
    setTimeout(() => { resumeBusy = false; refresh(); }, 2500);
    setTimeout(() => { resumeNote = ''; }, 15000);
  }

  // 2026-12-11: after RESUME LAST SHOW go to the remote page as soon as the show is running
  // (the resume is queued, so wait for the phase to leave setup -- up to ~20s).
  async function goRemoteWhenRunning() {
    for (let i = 0; i < 40; i++) {
      await new Promise((ok) => setTimeout(ok, 500));
      try {
        const st = await (await fetch('/api/show/status', {cache: 'no-store'})).json();
        if (st && st.show_phase === 'countdown') { window.location = '/countdown'; return; }
        if (st && st.show_phase && st.show_phase !== 'setup') { window.location = '/'; return; }
      } catch (e) {}
    }
  }

  refresh();
  setInterval(refresh, 3000);
})();
