// The in-page camera: a full-screen viewfinder with a shutter, so taking a photo never
// leaves the page. Browsers only hand a page the camera on a secure address (https, or
// localhost), so Camera.can is false on plain http and the pages keep their file inputs.
//
//   Camera.open({title, multi, onShot(file), onCode(text)})
//
// multi: stay open after a shot (a counter shows how many). onCode: called with the text of
// any QR code in view; return true to stop looking.
window.Camera = (() => {
  const can = !!(window.isSecureContext && navigator.mediaDevices &&
                 navigator.mediaDevices.getUserMedia);
  let stream = null, timer = null, root = null;

  const css = `
    .cam { position: fixed; inset: 0; z-index: 50; background: #000; color: #fff;
      display: flex; flex-direction: column; touch-action: manipulation; }
    .cam video { flex: 1; min-height: 0; width: 100%; object-fit: contain; background: #000; }
    .cam .top { display: flex; align-items: center; gap: 10px; padding: 10px 12px;
      padding-top: calc(10px + env(safe-area-inset-top)); }
    .cam .top b { flex: 1; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
    .cam .top small { opacity: .7; }
    .cam .top button { min-height: 40px; background: #222; color: #fff; border-color: #444; }
    .cam .bottom { display: flex; align-items: center; justify-content: center; gap: 24px;
      padding: 14px 12px calc(18px + env(safe-area-inset-bottom)); }
    .cam .shutter { width: 76px; height: 76px; min-height: 0; padding: 0; border-radius: 50%;
      background: #fff; border: 5px solid #999; }
    .cam .shutter:active { background: #bbb; }
    .cam .count { min-width: 3.5em; text-align: center; font-weight: 600; }
    .cam .say { position: absolute; left: 12px; right: 12px; top: 40%; text-align: center;
      background: rgba(0,0,0,.65); border-radius: 10px; padding: 12px; }
    .cam.flash video { opacity: .25; }`;

  function close() {
    clearInterval(timer); timer = null;
    if (stream) stream.getTracks().forEach(t => t.stop());
    stream = null;
    if (root) root.remove();
    root = null;
  }

  function frame(video, maxEdge) {
    const w = video.videoWidth, h = video.videoHeight;
    const k = maxEdge ? Math.min(1, maxEdge / Math.max(w, h)) : 1;
    const c = document.createElement('canvas');
    c.width = Math.round(w * k); c.height = Math.round(h * k);
    c.getContext('2d', {willReadFrequently: !!maxEdge}).drawImage(video, 0, 0, c.width, c.height);
    return c;
  }

  async function open({title = '', multi = false, onShot = null, onCode = null} = {}) {
    close();
    if (!document.getElementById('camcss')) {
      const s = document.createElement('style'); s.id = 'camcss'; s.textContent = css;
      document.head.appendChild(s);
    }
    root = document.createElement('div'); root.className = 'cam';
    root.innerHTML = `<div class="top"><b></b><small></small><button type="button">${multi ? 'Done' : 'Cancel'}</button></div>
      <video playsinline muted></video>
      <div class="bottom"><span class="count"></span><button type="button" class="shutter" aria-label="Take photo"></button><span class="count"></span></div>`;
    root.querySelector('b').textContent = title;
    const video = root.querySelector('video'), size = root.querySelector('small');
    const count = root.querySelector('.count'), shutter = root.querySelector('.shutter');
    root.querySelector('.top button').onclick = close;
    if (!onShot) root.querySelector('.bottom').style.visibility = 'hidden';
    document.body.appendChild(root);
    const say = text => {
      let d = root && root.querySelector('.say');
      if (!root) return;
      if (!text) { if (d) d.remove(); return; }
      if (!d) { d = document.createElement('div'); d.className = 'say'; root.appendChild(d); }
      d.textContent = text;
    };

    try {
      // Ask for more than any phone has; the browser gives the nearest it can.
      stream = await navigator.mediaDevices.getUserMedia({audio: false, video: {
        facingMode: {ideal: 'environment'}, width: {ideal: 4624}, height: {ideal: 3468}}});
    } catch (e) {
      say(e.name === 'NotAllowedError'
        ? 'The browser was not allowed to use the camera. Allow it for this site and try again.'
        : 'Could not open the camera (' + e.name + ').');
      return;
    }
    if (!root) { stream.getTracks().forEach(t => t.stop()); stream = null; return; }
    video.srcObject = stream;
    await video.play().catch(() => {});
    size.textContent = video.videoWidth + '×' + video.videoHeight;

    let taken = 0;
    shutter.onclick = () => {
      if (!video.videoWidth) return;
      const c = frame(video);
      root.classList.add('flash'); setTimeout(() => root && root.classList.remove('flash'), 120);
      c.toBlob(blob => {
        if (!blob) return;
        onShot(new File([blob], 'cam-' + Date.now() + '.jpg', {type: 'image/jpeg'}));
      }, 'image/jpeg', 0.92);
      if (multi) count.textContent = ++taken + (taken === 1 ? ' photo' : ' photos');
      else close();
    };

    if (onCode && window.jsQR) {
      timer = setInterval(() => {
        if (!root || !video.videoWidth) return;
        const c = frame(video, 800);
        const px = c.getContext('2d').getImageData(0, 0, c.width, c.height);
        const hit = jsQR(px.data, c.width, c.height, {inversionAttempts: 'dontInvert'});
        if (hit && hit.data && onCode(hit.data, say) === true) { clearInterval(timer); timer = null; }
      }, 300);
    }
    return {say, close};
  }

  return {can, open, close};
})();
