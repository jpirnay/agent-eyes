// Coordinates are fractions of the visible JPEG, excluding the letterbox.
const token = document.body.dataset.tapToken || location.hash.slice(1);
if (token) {
  document.body.classList.add('controls');
  const bar = document.createElement('section');
  bar.innerHTML = '<nav aria-label="Reader controls"><button id="back">Back</button><button id="pattern">Find screen</button><button id="detect">Suggest corners</button><button id="manual">Set screen</button><button id="confirm" hidden>Use corners</button><button id="release">Release serial</button></nav><span role="status"></span>';
  const overlay = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  overlay.setAttribute('viewBox', '0 0 1 1');
  overlay.setAttribute('preserveAspectRatio', 'none');
  document.body.append(overlay, bar);
  const message = bar.querySelector('span'), confirm = bar.querySelector('#confirm');
  const detect = bar.querySelector('#detect'), pattern = bar.querySelector('#pattern');
  let corners = [], armed = false, busy = false;
  const names = ['top left', 'top right', 'bottom right', 'bottom left'];

  let aspect = 0;
  function bounds() {
    const r = camera.getBoundingClientRect();
    const width = Math.min(r.width, r.height * aspect), height = width / aspect;
    return {left:r.left+(r.width-width)/2, top:r.top+(r.height-height)/2, width, height};
  }
  function draw() {
    if (camera.height) aspect = camera.width / camera.height;
    if (!aspect) return;
    const box = bounds();
    for (const [key, value] of Object.entries(box)) overlay.style[key] = value + 'px';
    const points = corners.map(p => p.join(',')).join(' ');
    overlay.replaceChildren();
    const line = document.createElementNS(overlay.namespaceURI, corners.length === 4 ? 'polygon' : 'polyline');
    line.setAttribute('points', points);
    line.setAttribute('fill', 'none');
    line.setAttribute('stroke', '#42e8ac');
    line.setAttribute('stroke-width', '3');
    line.setAttribute('vector-effect', 'non-scaling-stroke');
    overlay.append(line);
    confirm.hidden = armed || corners.length !== 4;
  }
  const key = "agent-eyes-corners-" + document.body.dataset.cameraKey;
  function reset() {
    corners = []; armed = false; draw();
    message.textContent = 'Select the top left of the active display.';
  }
  async function request(path, body) {
    const response = await fetch(path, {method:'POST', headers:{
      'Authorization':'Bearer ' + token, 'Content-Type':'application/json'
    }, body:JSON.stringify(body)});
    if (!response.ok) throw new Error((await response.text()).trim());
    return response.json();
  }
  bar.querySelector('#manual').onclick = () => { if (!busy) reset(); };
  detect.hidden = pattern.hidden = !document.body.hasAttribute('data-opencv');
  pattern.onclick = async () => {
    if (busy) return;
    busy = true; reset();
    message.textContent = 'Drawing the pattern on the reader…';
    try {
      corners = (await request('/pattern', {zoom: initialZoom})).corners;
      message.textContent = 'Found the screen from its pattern. Check the outline, then use the corners.';
    } catch (e) { message.textContent = e.message; }
    finally { busy = false; draw(); }
  };
  detect.onclick = async () => {
    if (busy) return;
    busy = true; reset();
    try {
      corners = (await request('/detect', {zoom: initialZoom})).corners;
      message.textContent = 'Check the outline against the active display.';
    } catch (e) { message.textContent = e.message; }
    finally { busy = false; draw(); }
  };
  confirm.onclick = async () => {
    if (busy) return;
    busy = true;
    try {
      await request('/calibrate', {corners});
      localStorage.setItem(key, JSON.stringify(corners));
      armed = true; message.textContent = 'Tap inside the outline to control the reader.';
    } catch (e) { message.textContent = e.message; }
    finally { busy = false; draw(); }
  };
  camera.onclick = async e => {
    if (busy || !aspect || status.textContent) return;
    const box = bounds();
    const point = [(e.clientX-box.left)/box.width,(e.clientY-box.top)/box.height];
    if (point.some(n => n<0 || n>1)) return;
    if (!armed) {
      if (corners.length === 4) return;
      corners.push(point); draw();
      message.textContent = corners.length === 4 ? 'Check the outline, then use the corners.' : 'Select ' + names[corners.length] + '.';
      return;
    }
    busy = true;
    try {
      const result = await request('/tap', {point, corners});
      message.textContent = result.command + (result.ack ? ' — acknowledged' : ' — sent, no TAP_OK received');
    } catch (e) { message.textContent = e.message; }
    finally { busy = false; }
  };
  bar.querySelector('#back').onclick = async () => {
    if (busy) return;
    busy = true;
    try {
      const result = await request('/back', {});
      message.textContent = result.ack ? 'Back key acknowledged.' : 'Back sent. No acknowledgment from the reader.';
    } catch (e) { message.textContent = e.message; }
    finally { busy = false; }
  };
  bar.querySelector('#release').onclick = async () => {
    if (busy) return;
    busy = true;
    try { message.textContent = (await request('/release', {})).message; }
    catch (e) { message.textContent = e.message; }
    finally { busy = false; }
  };
  new ResizeObserver(draw).observe(camera);
  camera.addEventListener('framesize', draw);
  reset();
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if (Array.isArray(saved) && saved.length === 4) {
      corners = saved; draw();
      message.textContent = 'Verify the saved outline, then use the corners.';
    }
  } catch {}
}
